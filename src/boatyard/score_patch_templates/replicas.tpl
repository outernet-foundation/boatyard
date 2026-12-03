# Pool-size marker for workloads declaring boatyard/replicas: the
# annotation value is a slot marker interpolated from the values file
# at up, never an authored count, and compose's own interpolation
# enforces the unset slot. The marker rides the service label because
# score-compose's typed output model refuses non-int replicas values,
# and the compose post-pass materializes the label into
# deploy.replicas after the tool has exited. Compose-only consumption,
# no k8s twin: the k8s path accepts the annotation in the vocabulary
# and consumes nothing, activation there stays KEDA for the
# reconstructor and always-on for the localizer. The value is
# validated by the workload lens before generation (templates are
# data and cannot refuse). Presence is the trigger, the annotation
# value the marker.
{{- $matched := false }}
{{- range $workloadName, $workload := .Workloads }}
{{- $replicas := dig "metadata" "annotations" "boatyard/replicas" "" $workload }}
{{- if $replicas }}
{{- range $containerName, $_ := $workload.containers }}
{{- $matched = true }}
- op: set
  path: services.{{ $workloadName }}-{{ $containerName }}.labels.boatyard/replicas
  value: {{ $replicas }}
  description: Replicas slot {{ $replicas }} for the {{ $workloadName }}-{{ $containerName }} service
{{- end }}
{{- end }}
{{- end }}
{{- if not $matched }}
[]
{{- end }}
