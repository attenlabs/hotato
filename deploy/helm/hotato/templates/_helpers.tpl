{{- define "hotato.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "hotato.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "hotato.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
{{ include "hotato.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "hotato.selectorLabels" -}}
app.kubernetes.io/name: {{ include "hotato.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "hotato.image" -}}
{{- printf "%s:%s" .Values.image.repository (default (printf "%s-cloud" .Chart.AppVersion) .Values.image.tag) -}}
{{- end -}}

{{- define "hotato.secretName" -}}
{{- default (include "hotato.fullname" .) .Values.secrets.existingSecret -}}
{{- end -}}

{{- define "hotato.postgresName" -}}
{{- printf "%s-postgresql" (include "hotato.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* true when the console trusts one proxy's forwarded headers */}}
{{- define "hotato.trustProxy" -}}
{{- if kindIs "invalid" .Values.console.trustProxy -}}
{{- .Values.ingress.enabled -}}
{{- else -}}
{{- .Values.console.trustProxy -}}
{{- end -}}
{{- end -}}

{{/* The console's public URL: console.publicUrl, else the first ingress host. */}}
{{- define "hotato.publicUrl" -}}
{{- if .Values.console.publicUrl -}}
{{- .Values.console.publicUrl -}}
{{- else if .Values.ingress.enabled -}}
{{- $host := (index .Values.ingress.hosts 0).host -}}
{{- printf "%s://%s" (ternary "https" "http" (gt (len .Values.ingress.tls) 0)) $host -}}
{{- end -}}
{{- end -}}

{{/*
A Secret value, base64: the one given in values, else the one already stored in
the release's Secret (so upgrades keep it), else a new random one.
Call with (list $storedData "KEY" $given $length).
*/}}
{{- define "hotato.keep" -}}
{{- $data := index . 0 -}}
{{- $key := index . 1 -}}
{{- $given := index . 2 -}}
{{- $length := index . 3 -}}
{{- if $given -}}
{{- $given | b64enc -}}
{{- else if hasKey $data $key -}}
{{- index $data $key -}}
{{- else -}}
{{- randAlphaNum $length | b64enc -}}
{{- end -}}
{{- end -}}
