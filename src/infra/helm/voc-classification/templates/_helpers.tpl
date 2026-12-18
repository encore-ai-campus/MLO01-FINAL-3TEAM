{{- define "voc.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* A pinned digest overrides the workstation tag. */}}
{{- define "voc.image" -}}
{{- if .digest -}}
{{ printf "%s@%s" .repository .digest }}
{{- else -}}
{{ printf "%s:%s" .repository .tag }}
{{- end -}}
{{- end -}}

{{- define "voc.modelName" -}}
{{- printf "%s-%s" (.root.Release.Name | trunc 30 | trimSuffix "-") .version -}}
{{- end -}}

{{- define "voc.modelVersion" -}}
{{- if .modelUri -}}
{{- printf "mlflow-%s" (sha256sum .modelUri | trunc 24) -}}
{{- else -}}
{{- .version -}}
{{- end -}}
{{- end -}}

{{- define "voc.workerName" -}}
{{- printf "%s-worker" .Release.Name -}}
{{- end -}}

{{- define "voc.sentimentName" -}}
{{- printf "%s-sentiment" (.Release.Name | trunc 40 | trimSuffix "-") -}}
{{- end -}}

{{- define "voc.security" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: [ALL]
{{- end -}}

{{- define "voc.podSecurity" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "voc.databaseEnv" -}}
- name: DATABASE_URL
  valueFrom:
    secretKeyRef:
      name: {{ .Values.worker.databaseSecret.name | quote }}
      key: {{ .Values.worker.databaseSecret.key | quote }}
{{- end -}}

{{- define "voc.categoryModel" -}}
{{- $category := deepCopy .Values.models.stable -}}
{{- if $category.modelUri -}}
{{- $_ := unset $category "customerFeatures" -}}
{{- end -}}
{{- $category = mergeOverwrite $category (.Values.models.category | default dict) -}}
{{- toYaml (omit $category "modelUri" "deploymentRequest") -}}
{{- end -}}

{{- define "voc.featureStoreEnv" -}}
{{- $secret := .secret -}}
{{- range .keys }}
- name: {{ . }}
  valueFrom:
    secretKeyRef: {name: {{ $secret | quote }}, key: {{ . }}}
{{- end }}
{{- end }}

{{- define "voc.modelPodSpec" -}}
{{- $registry := not (empty .model.modelUri) -}}
{{- $image := ternary .root.Values.modelInit.servingImage .model.image $registry -}}
automountServiceAccountToken: false
securityContext:
  {{- include "voc.podSecurity" .root | nindent 2 }}
  {{- if $registry }}
  fsGroup: 10001
  {{- end }}
{{- with .root.Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- if $registry }}
initContainers:
  - name: fetch-model
    image: {{ include "voc.image" .root.Values.modelInit.image | quote }}
    imagePullPolicy: {{ .root.Values.imagePullPolicy }}
    securityContext:
      {{- include "voc.security" .root | nindent 6 }}
    envFrom:
      - secretRef:
          name: {{ required "modelInit.secretName is required for modelUri" .root.Values.modelInit.secretName | quote }}
    env:
      - name: MODEL_URI
        value: {{ .model.modelUri | quote }}
      - name: MODEL_CUSTOMER_FEATURES
        value: {{ .model.customerFeatures | default false | quote }}
    resources:
      {{- toYaml .root.Values.resources.model | nindent 6 }}
    volumeMounts:
      - {name: model-files, mountPath: /model-volume}
      - {name: tmp, mountPath: /tmp}
{{- end }}
containers:
  - name: model
    image: {{ include "voc.image" $image | quote }}
    imagePullPolicy: {{ .root.Values.imagePullPolicy }}
    securityContext:
      {{- include "voc.security" .root | nindent 6 }}
    ports:
      - {name: http, containerPort: 8080}
    env:
      - name: MODEL_VERSION
        value: {{ include "voc.modelVersion" .model | quote }}
      {{- if and .root.Values.featureStoreSecret (ne (.analysisKinds | default "sentiment") "category") }}
      {{- include "voc.featureStoreEnv" (dict "secret" .root.Values.featureStoreSecret "keys" (list "FEATURE_STORE_URL" "FEATURE_STORE_TOKEN" "FEATURE_STORE_RELEASE_ID")) | nindent 6 }}
      {{- end }}
      {{- if $registry }}
      - {name: MODEL_PATH, value: /opt/model}
      - {name: MODEL_DOMAIN_MAP, value: /opt/model/domains.json}
      {{- $threads := ternary (.root.Values.modelInit.sentimentThreads | default 2) 2 (eq (.analysisKinds | default "sentiment") "sentiment") }}
      - {name: OMP_NUM_THREADS, value: {{ $threads | quote }}}
      - {name: MKL_NUM_THREADS, value: {{ $threads | quote }}}
      {{- if eq (int $threads) 1 }}
      - {name: OMP_WAIT_POLICY, value: "PASSIVE"}
      {{- end }}
      - {name: TOKENIZERS_PARALLELISM, value: "false"}
      - {name: HF_HOME, value: /tmp/huggingface}
      {{- else if .model.backend }}
      - name: MODEL_BACKEND
        value: {{ .model.backend | quote }}
      {{- end }}
      {{- if or .rollout .analysisKinds }}
      - name: MODEL_ANALYSIS_KINDS
        value: {{ .analysisKinds | default "sentiment" | quote }}
      {{- end }}
      {{- if .rollout }}
      - name: MODEL_REPLICA_SET
        valueFrom:
          fieldRef: {fieldPath: "metadata.labels['rollouts-pod-template-hash']"}
      {{- end }}
    startupProbe:
      httpGet: {path: /readyz, port: http}
      periodSeconds: 2
      failureThreshold: 60
    readinessProbe:
      httpGet: {path: /readyz, port: http}
      periodSeconds: 5
    livenessProbe:
      httpGet: {path: /livez, port: http}
      periodSeconds: 15
    resources:
      {{- toYaml .root.Values.resources.model | nindent 6 }}
    volumeMounts:
      - {name: tmp, mountPath: /tmp}
      {{- if $registry }}
      - {name: model-files, mountPath: /opt/model, subPath: checkpoint, readOnly: true}
      {{- end }}
volumes:
  - {name: tmp, emptyDir: {}}
  {{- if $registry }}
  - {name: model-files, emptyDir: {}}
  {{- end }}
{{- end -}}
