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

{{- define "voc.modelPodSpec" -}}
automountServiceAccountToken: false
securityContext:
  {{- include "voc.podSecurity" .root | nindent 2 }}
{{- with .root.Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
containers:
  - name: model
    image: {{ include "voc.image" .model.image | quote }}
    imagePullPolicy: {{ .root.Values.imagePullPolicy }}
    securityContext:
      {{- include "voc.security" .root | nindent 6 }}
    ports:
      - {name: http, containerPort: 8080}
    env:
      - name: MODEL_VERSION
        value: {{ .model.version | quote }}
      {{- with .model.backend }}
      - name: MODEL_BACKEND
        value: {{ . | quote }}
      {{- end }}
      {{- if .rollout }}
      - name: MODEL_ANALYSIS_KINDS
        value: sentiment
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
volumes:
  - {name: tmp, emptyDir: {}}
{{- end -}}
