{{/*
Render a pinned image reference. Mirrors the helper in
repos/auto-sre/helm/autosre/templates/_helpers.tpl so the chart authoring
shape is consistent across the appliance.
Usage: {{ include "autoswe.image" .Values.images.journeyServer }}
*/}}
{{- define "autoswe.image" -}}
{{- if .digest -}}
{{ .repository }}@{{ .digest }}
{{- else -}}
{{ .repository }}:{{ .tag }}
{{- end -}}
{{- end }}

{{- define "autoswe.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "autoswe.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/* Common labels */}}
{{- define "autoswe.labels" -}}
helm.sh/chart: {{ include "autoswe.chart" . }}
app.kubernetes.io/name: {{ include "autoswe.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/* journey-server */}}
{{- define "autoswe.journeyServer.name" -}}{{ .Release.Name }}-journey-server{{- end }}
{{- define "autoswe.journeyServer.labels" -}}
{{ include "autoswe.labels" . }}
app.kubernetes.io/component: journey-server
{{- end }}
{{- define "autoswe.journeyServer.selectorLabels" -}}
app.kubernetes.io/name: {{ include "autoswe.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: journey-server
{{- end }}

{{/* orchestrator */}}
{{- define "autoswe.orchestrator.name" -}}{{ .Release.Name }}-orchestrator{{- end }}
{{- define "autoswe.orchestrator.serviceAccount" -}}{{ .Release.Name }}-orchestrator{{- end }}
{{- define "autoswe.orchestrator.labels" -}}
{{ include "autoswe.labels" . }}
app.kubernetes.io/component: orchestrator
{{- end }}
{{- define "autoswe.orchestrator.selectorLabels" -}}
app.kubernetes.io/name: {{ include "autoswe.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: orchestrator
{{- end }}
