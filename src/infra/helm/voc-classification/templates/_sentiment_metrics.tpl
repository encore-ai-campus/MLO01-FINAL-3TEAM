{{- define "voc.sentimentSignals" -}}
{{- $service := printf "%s-%s-%s-8080@kubernetescrd" .namespace .name .lane -}}
{{- $http := printf "job=\"voc-sentiment-traefik\",namespace=%q,service=%q,method=\"POST\"" .namespace $service -}}
{{- $model := printf "job=\"voc-sentiment-model\",namespace=%q,lane=%q,replica_set=%q" .namespace .lane .hash -}}
{{- $requests := printf "sum(increase(traefik_service_requests_total{%s}[5m]))" $http -}}
{{- $errors := printf "sum(increase(traefik_service_requests_total{%s,code=~\"[45]..\"}[5m]))" $http -}}
{{- dict
  "http-requests" $requests
  "http-error-rate" (printf "((%s or on() (0 * %s)) / %s)" $errors $requests $requests)
  "http-p95" (printf "histogram_quantile(0.95, sum by(le) (rate(traefik_service_request_duration_seconds_bucket{%s}[5m])))" $http)
  "model-count" (printf "sum(increase(voc_model_canary_prediction_seconds_count{%s}[5m]))" $model)
  "model-p95" (printf "histogram_quantile(0.95, sum by(le) (rate(voc_model_canary_prediction_seconds_bucket{%s}[5m])))" $model)
  | toJson -}}
{{- end -}}
