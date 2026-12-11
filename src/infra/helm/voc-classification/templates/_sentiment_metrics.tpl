{{- define "voc.sentimentAnalysisName" -}}
{{- if .index }}{{ printf "%s-%d" .name (add1 .index) }}{{ else }}{{ .name }}{{ end }}
{{- end -}}

{{- define "voc.sentimentSignals" -}}
{{- $service := printf "%s-%s-%s-8080@kubernetescrd" .namespace .name .lane -}}
{{- $http := printf "job=\"voc-sentiment-traefik\",namespace=%q,service=%q,method=\"POST\"" .namespace $service -}}
{{- $model := printf "job=\"voc-sentiment-model\",namespace=%q,lane=%q,replica_set=%q" .namespace .lane .hash -}}
{{- $requests := printf "sum(increase(traefik_service_requests_total{%s}[%s]))" $http .window -}}
{{- $errors := printf "sum(increase(traefik_service_requests_total{%s,code=~\"[45]..\"}[%s]))" $http .window -}}
{{- $memory := printf "voc_model_container_memory_ratio{%s}" $model -}}
{{- dict
  "http-requests" (printf "(%s or on() vector(0))" $requests)
  "http-error-rate" (printf "((%s or on() (0 * %s)) / %s)" $errors $requests $requests)
  "http-p95" (printf "histogram_quantile(0.95, sum by(le) (rate(traefik_service_request_duration_seconds_bucket{%s}[%s])))" $http .window)
  "model-count" (printf "(sum(increase(voc_model_canary_prediction_seconds_count{%s}[%s])) or on() vector(0))" $model .window)
  "model-p95" (printf "histogram_quantile(0.95, sum by(le) (rate(voc_model_canary_prediction_seconds_bucket{%s}[%s])))" $model .window)
  "cpu" (printf "max(rate(voc_model_container_cpu_seconds_total{%s}[%s]) / voc_model_container_cpu_limit_cores{%s})" $model .window $model)
  "memory" (printf "max(max_over_time(%s[%s]) and %s)" $memory .window $memory)
  | toJson -}}
{{- end -}}

{{- define "voc.sentimentObservation" -}}
{{- $offset := mul .index 4294967296 -}}
{{- /* The negative fallback survives the offset and denotes a missing observation.
       The bounded value keeps one slot from ever reaching the next slot when sorted. */ -}}
label_replace(({{ $offset }} + (clamp_max(({{ .query }}) >= 0, 4294967294) or on() vector(-1))), "slot", {{ printf "%02d" (int .index) | quote }}, "", "")
{{- end -}}
