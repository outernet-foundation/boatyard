from __future__ import annotations

import re
import sys
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, NamedTuple

import typer
import yaml
from bashrun.bash import CalledProcessError, bash, bash_check

from boatyard.build import run_build
from boatyard.compose import install_compose
from boatyard.crane import install_crane
from boatyard.lock import OciArtifactManifest
from boatyard.models.config_file import (
    EDGE_IMAGE,
    EDGE_LISTEN_PORT,
    GATEWAY_SERVICE_NAME,
    ConfigFile,
    PublishedPort,
    double_dollars,
)
from boatyard.models.lock_file import LockFile
from boatyard.models.values_file import ValuesFile
from boatyard.models.workload import REPLICAS_SLOT_PATTERN
from boatyard.paths import DEFAULT_CONFIG_PATH, LOCK_PATH, VALUES_FILE
from boatyard.resolve import AssemblyPlan, BundleProject, GatewayPlan, resolve
from boatyard.temp import quote_command_token
from boatyard.yaml import Yaml

# Name the gateway's Caddyfile configs key
GATEWAY_CONFIG_NAME = "boatyard-gateway-caddyfile"
# Compose's recreate hash covers labels but not configs content; the sha carries the Caddyfile identity into the hash
GATEWAY_CONFIG_SHA_LABEL = "boatyard.gateway-config-sha"
# The same trap for bundle services: the override carries each service's configs sha as a label
CONFIG_SHA_LABEL = "boatyard.config-sha"

app = typer.Typer()


class BundleInvocation(NamedTuple):
    bundle: BundleProject
    bundle_files: list[Path]
    override_file: Path


@app.command()
def up(
    quiet_pull: Annotated[
        bool,
        typer.Option("--quiet-pull", "-q", help="Suppress per-layer pull progress (still shows pull/push totals)."),
    ] = False,
    build: Annotated[
        bool,
        typer.Option("--build", help="Build all images locally before bringing the stack up"),
    ] = False,
) -> None:
    # Load the config, lock, and machine values from the working directory
    root = Path.cwd()
    config = ConfigFile.load(root / DEFAULT_CONFIG_PATH)

    # If the values file is missing, refuse
    if not (root / VALUES_FILE).exists():
        raise ValueError(f"{VALUES_FILE.as_posix()} is required")
    lock = LockFile.load(config.root / LOCK_PATH, config)
    config_values = ValuesFile.load(root / VALUES_FILE)

    # Resolve the assembly plan
    plan = resolve(config, lock, config_values)
    materialized: list[Path] = []

    try:
        _orchestrate_up(plan, config_values, materialized, quiet_pull=quiet_pull, build=build)
    except CalledProcessError as error:
        # Exit naming the failing project, keeping the artifacts
        raise SystemExit(_retained_report(_failing_project(error), materialized)) from None
    except BaseException:
        # Print the kept artifacts, then re-raise
        print(_retained_report(None, materialized))
        raise

    # Remove the materialized files
    for path in materialized:
        path.unlink(missing_ok=True)


def _orchestrate_up(
    plan: AssemblyPlan,
    values: ValuesFile,
    materialized: list[Path],
    *,
    quiet_pull: bool,
    build: bool,
) -> None:
    config = plan.config
    auth_entries = {row.name for row in config.service_entries if row.auth}
    shared_network_name = f"{config.project_name}-shared"

    # Materialize the env file every invocation shares
    with NamedTemporaryFile(
        "w", suffix=".env", prefix="boatyard-env-", delete=False, encoding="utf-8", newline="\n"
    ) as handle:
        handle.write(render_env_entries(plan.env))
    env_file = Path(handle.name)
    materialized.append(env_file)

    # If a gateway is declared, materialize its document first
    gateway_file = (
        _materialize(
            materialized,
            "boatyard-gateway-",
            render_gateway_document(plan, auth_entries),
        )
        if plan.gateway is not None
        else None
    )

    # Materialize each bundle's compose files and its override document
    invocations: list[BundleInvocation] = []
    for bundle in plan.bundles:
        # If the bundle is local, read its committed compose file
        if bundle.bundle_path is not None:
            compose_files = [bundle.bundle_path]
        else:
            # Fetch the remote bundle's texts via crane
            install_crane()
            texts = OciArtifactManifest.fetch_compose_texts(bundle.pinned_reference or "")
            compose_files = [_materialize(materialized, "boatyard-bundle-", text) for text in texts]
        override_file = _materialize(
            materialized,
            "boatyard-override-",
            render_override_document(shared_network_name, bundle, values, bundle.declared_ports, plan.env),
        )
        invocations.append(BundleInvocation(bundle=bundle, bundle_files=compose_files, override_file=override_file))

    # If any project exists, create the shared network first
    if invocations or gateway_file is not None:
        # If the network does not exist, create it
        if not bash_check(f"docker network inspect {shared_network_name}"):
            bash(f"docker network create {shared_network_name}")

    # If build is set, build the local images first
    if build:
        run_build(config=config)

    # Create every bundle stopped, then start everything but held services
    pull_arguments = ["--pull", "missing", *(["--quiet-pull"] if quiet_pull else [])]
    for invocation in invocations:
        # Leave held services out of the start step
        command_files = [*invocation.bundle_files, invocation.override_file]
        _run_compose(
            plan,
            env_file,
            command_files,
            invocation.bundle.project_name,
            ["up", *pull_arguments, "-d", "--no-start"],
        )
        started = sorted(set(invocation.bundle.services) - set(invocation.bundle.held_services))
        if started:
            _run_compose(
                plan,
                env_file,
                command_files,
                invocation.bundle.project_name,
                ["start", *started],
            )

    # If a gateway is declared, bring it up one-shot; boatyard renders carry no bundle annotations
    if gateway_file is not None:
        _run_compose(plan, env_file, [gateway_file], config.project_name, ["up", *pull_arguments, "-d"])


def _run_compose(
    plan: AssemblyPlan,
    env_file: Path,
    compose_files: list[Path],
    project_name: str,
    arguments: list[str],
) -> None:
    # Spell the one compose invocation; the scrub defeats env-file precedence
    install_compose()
    root = plan.config.root
    quoted_arguments = [quote_command_token(argument) for argument in arguments]
    files_argument = "".join(f" -f {quote_command_token(str(compose_file))}" for compose_file in compose_files)
    scrub = "".join(f" -u {quote_command_token(name)}" for name in sorted(set(plan.env)))
    prefix = (
        f"docker-compose -p {quote_command_token(project_name)}{files_argument} "
        f"--project-directory {quote_command_token(str(root))} --env-file {quote_command_token(str(env_file))}"
    )
    # If not on Windows, prefix the env scrub
    if scrub and sys.platform != "win32":
        prefix = f"env{scrub} {prefix}"
    bash(" ".join([prefix, *quoted_arguments]))


def _materialize(materialized: list[Path], prefix: str, text: str) -> Path:
    with NamedTemporaryFile("w", suffix=".yaml", prefix=prefix, delete=False, encoding="utf-8") as handle:
        handle.write(text)
    path = Path(handle.name)
    materialized.append(path)
    return path


def _failing_project(error: CalledProcessError) -> str | None:
    # Read the project from the failing command's -p flag
    match = re.search(r"-p (\S+)", error.cmd if isinstance(error.cmd, str) else "")
    return match.group(1) if match is not None else None


def _retained_report(project: str | None, materialized: list[Path]) -> str:
    # Report the failure and the kept artifacts
    named = f"the project {project} failed; " if project is not None else "up failed; "
    return named + "kept artifacts for inspection: " + ", ".join(str(path) for path in materialized)


def render_env_entries(entries: Mapping[str, str]) -> str:
    # Render the entries as sorted dotenv lines
    return "".join(f"{name}={reference}\n" for name, reference in sorted(entries.items()))


def render_override_document(
    shared_network_name: str,
    bundle: BundleProject,
    values: ValuesFile,
    declared_ports: dict[str, list[tuple[int, int, str]]],
    env: Mapping[str, str],
) -> str:
    # Hand-render the !reset spelling safe_dump cannot write
    lines = ["networks:", f"  {shared_network_name}:", "    external: true"]
    if bundle.services:
        lines.append("services:")
    for service_name in bundle.services:
        lines.extend((
            f"  {service_name}:",
            "    networks:",
            f"      {shared_network_name}:",
            f"        aliases: [{bundle.entry_name}-{service_name}]",
        ))
        ports = _override_ports(bundle, service_name, values, declared_ports)
        if ports:
            lines.append("    ports:")
            lines.extend(f"      - {_port_entry(port)}" for port in ports)
        marker = bundle.replica_markers.get(service_name)
        if marker is not None:
            lines.append("    deploy:")
            lines.append(f"      replicas: {resolve_replica_marker(marker, env)}")
        config_sha = bundle.config_shas.get(service_name)
        if config_sha is not None:
            lines.append("    labels:")
            lines.append(f"      {CONFIG_SHA_LABEL}: {config_sha}")
        if service_name in bundle.container_names:
            lines.append("    container_name: !reset null")
    return "\n".join(lines) + "\n"


def _override_ports(
    bundle: BundleProject,
    service_name: str,
    values: ValuesFile,
    declared_ports: dict[str, list[tuple[int, int, str]]],
) -> list[PublishedPort]:
    # Re-publish only the ports the bundle text does not declare
    declared = set(declared_ports.get(service_name, []))
    return [
        port.model_copy(update={"published": values.ports.get(service_name, port.published)})
        for port in bundle.effective_ports
        if port.service == service_name
        and (values.ports.get(service_name, port.published), port.target, port.protocol) not in declared
    ]


def _port_entry(port: PublishedPort) -> str:
    fields = [f"published: {port.published}", f"target: {port.target}"]
    if port.protocol != "tcp":
        fields.append(f"protocol: {port.protocol}")
    if port.host_ip is not None:
        fields.append(f"host_ip: {port.host_ip}")
    return "{" + ", ".join(fields) + "}"


def resolve_replica_marker(marker: str, env: Mapping[str, str]) -> str:
    # A bare count rides through; a slot marker resolves against the env table the per-run
    # dotenv writes, raising the marker's own message when the value is absent
    if REPLICAS_SLOT_PATTERN.fullmatch(marker) is None:
        return marker
    name, _separator, tail = marker[2:-1].partition(":")
    value = env.get(name)
    if value:
        return value
    if tail.startswith("-"):
        return tail[1:]
    if tail.startswith("?"):
        raise ValueError(tail[1:])
    raise ValueError(f"{name} is not set in boatyard.values.yaml")


def render_gateway_document(plan: AssemblyPlan, auth_entries: set[str]) -> str:
    gateway = _require_gateway(plan)
    project_name = plan.config.project_name
    shared_network_name = f"{project_name}-shared"

    # If an auth option is selected without a public face, refuse
    if any(bundle.entry_name in auth_entries for bundle in plan.bundles) and gateway.public_face is None:
        raise ValueError("an auth option is selected; public_host is required in boatyard.values.yaml")
    caddyfile = render_caddyfile(gateway, auth_entries)
    document: dict[str, Yaml] = {
        "name": project_name,
        "networks": {shared_network_name: {"external": True}},
        "services": {
            GATEWAY_SERVICE_NAME: {
                "image": EDGE_IMAGE,
                "configs": [{"source": GATEWAY_CONFIG_NAME, "target": "/etc/caddy/Caddyfile"}],
                "ports": [{"target": EDGE_LISTEN_PORT, "published": gateway.port, "protocol": "tcp"}],
                "networks": {shared_network_name: None},
                "labels": {GATEWAY_CONFIG_SHA_LABEL: sha256(caddyfile.encode("utf-8")).hexdigest()},
            }
        },
        "configs": {GATEWAY_CONFIG_NAME: {"content": double_dollars(caddyfile)}},
    }
    return yaml.safe_dump(document, sort_keys=False, default_flow_style=False)


def render_caddyfile(gateway: GatewayPlan, auth_entries: set[str]) -> str:
    # Render one handle block per route in the gateway plan's specificity order
    lines = [f":{EDGE_LISTEN_PORT} {{"]
    rendered_entries: set[str] = set()
    for entry_name, route in gateway.routes:
        upstream = f"{entry_name}-{route.upstream}"
        opener = (
            ("\thandle_path" if route.strip_prefix else "\thandle")
            + ("" if route.path == "/*" else f" {route.path}")
            + " {"
        )

        # If this is an auth entry's first block, bake the public face as literals
        if entry_name in auth_entries and entry_name not in rendered_entries and gateway.public_face is not None:
            face = gateway.public_face
            lines.extend((
                opener,
                *[
                    f"\t\treverse_proxy {upstream} {{",
                    f"\t\t\theader_up X-Forwarded-Proto {face.scheme}",
                    f"\t\t\theader_up X-Forwarded-Port {face.port}",
                    "\t\t}",
                ],
                "\t}",
            ))
            rendered_entries.add(entry_name)
            continue

        rendered_entries.add(entry_name)
        lines.extend((opener, *[f"\t\treverse_proxy {upstream}"], "\t}"))
    lines.append("}")
    return "\n".join(lines) + "\n"


def _require_gateway(plan: AssemblyPlan) -> GatewayPlan:
    if plan.gateway is None:
        raise ValueError("the gateway document renders only against a declared gateway")
    return plan.gateway
