{{- define "canary.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{- define "canary.image" -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ required "set image.tag or image.digest" .Values.image.tag }}
{{- end -}}
{{- end }}

{{- define "canary.modelUrls" -}}
{{- $urls := dict -}}
{{- range .Values.models -}}
{{- $_ := set $urls . (printf "http://%s-model-%s" $.Release.Name .) -}}
{{- end -}}
{{- toJson $urls -}}
{{- end }}

{{- define "canary.podSecurity" -}}
automountServiceAccountToken: false
enableServiceLinks: false
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  seccompProfile: { type: RuntimeDefault }
{{- end }}

{{- define "canary.containerSecurity" -}}
securityContext:
  allowPrivilegeEscalation: false
  readOnlyRootFilesystem: true
  capabilities: { drop: [ALL] }
{{- end }}

{{- /* Shared by all three Python services. The preStop sleep lets Services stop sending traffic first. */ -}}
{{- define "canary.appContainer" -}}
image: {{ include "canary.image" . }}
imagePullPolicy: IfNotPresent
{{ include "canary.containerSecurity" . }}
ports:
  - { name: http, containerPort: 8000 }
  - { name: metrics, containerPort: 9090 }
startupProbe:
  httpGet: { path: /readyz, port: http }
  periodSeconds: 2
  failureThreshold: 60
livenessProbe:
  httpGet: { path: /healthz, port: http }
  periodSeconds: 10
  timeoutSeconds: 3
  failureThreshold: 3
readinessProbe:
  httpGet: { path: /readyz, port: http }
  periodSeconds: 3
  timeoutSeconds: 2
  failureThreshold: 2
lifecycle:
  preStop:
    sleep: { seconds: 5 }
volumeMounts:
  - { name: tmp, mountPath: /tmp }
{{- end }}

{{- define "canary.secretEnv" -}}
- name: {{ .name | default .key }}
  valueFrom:
    secretKeyRef: { name: {{ .secret }}, key: {{ .key }} }
{{- end }}

{{- define "canary.scaling" -}}
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: {{ .name }}
  labels: {{- include "canary.labels" .root | nindent 4 }}
spec:
  scaleTargetRef: { apiVersion: apps/v1, kind: Deployment, name: {{ .name }} }
  minReplicas: {{ .size.minReplicas }}
  maxReplicas: {{ .size.maxReplicas }}
  metrics:
    - type: Resource
      resource:
        name: cpu
        target: { type: Utilization, averageUtilization: {{ .root.Values.autoscaling.targetCpuPercent }} }
---
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: {{ .name }}
  labels: {{- include "canary.labels" .root | nindent 4 }}
spec:
  maxUnavailable: 1
  selector:
    matchLabels: {{- .selector | nindent 6 }}
{{- end }}
