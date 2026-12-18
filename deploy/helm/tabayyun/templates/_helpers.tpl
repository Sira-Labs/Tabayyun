{{/* Names, labels and the image references of the Tabayyun chart. */}}

{{- define "tabayyun.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "tabayyun.fullname" -}}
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

{{- define "tabayyun.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
app.kubernetes.io/name: {{ include "tabayyun.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/* Call with (dict "root" . "component" "api"); the selector labels of one component. */}}
{{- define "tabayyun.selectorLabels" -}}
app.kubernetes.io/name: {{ include "tabayyun.name" .root }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "tabayyun.apiImage" -}}
{{- if .Values.api.digest -}}
{{ .Values.api.repository }}@{{ .Values.api.digest }}
{{- else -}}
{{ .Values.api.repository }}:{{ .Values.api.tag | default .Chart.AppVersion }}
{{- end -}}
{{- end -}}

{{- define "tabayyun.webImage" -}}
{{- if .Values.web.digest -}}
{{ .Values.web.repository }}@{{ .Values.web.digest }}
{{- else -}}
{{ .Values.web.repository }}:{{ .Values.web.tag | default .Chart.AppVersion }}
{{- end -}}
{{- end -}}

{{- define "tabayyun.secretName" -}}
{{- required "existingSecret is required: name a Secret holding the environment of deploy/.env.example (POSTGRES_PASSWORD, TABAYYUN_APP_DB_PASSWORD, ...)" .Values.existingSecret -}}
{{- end -}}

{{/* Both database URLs of the api: the table owner's migration URL and the app login's. The
password keys are named explicitly so a Secret missing one fails the pod naming the key
instead of leaving $(...) literal. */}}
{{- define "tabayyun.databaseEnv" -}}
{{- if .Values.postgres.enabled }}
- name: POSTGRES_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "tabayyun.secretName" . }}
      key: POSTGRES_PASSWORD
- name: TABAYYUN_MIGRATION_DATABASE_URL
  value: {{ printf "postgresql+psycopg://tabayyun:%s@%s-postgres:5432/tabayyun" "$(POSTGRES_PASSWORD)" (include "tabayyun.fullname" .) | quote }}
{{- else }}
- name: TABAYYUN_MIGRATION_DATABASE_URL
  valueFrom:
    secretKeyRef:
      name: {{ include "tabayyun.secretName" . }}
      key: TABAYYUN_MIGRATION_DATABASE_URL
      optional: true
{{- end }}
{{- include "tabayyun.databaseUrlEnv" . }}
{{- end -}}

{{/* The app login's URL: the api and the workers. Only the api gets the owner's migration URL. */}}
{{- define "tabayyun.databaseUrlEnv" -}}
{{- if .Values.postgres.enabled }}
- name: TABAYYUN_APP_DB_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "tabayyun.secretName" . }}
      key: TABAYYUN_APP_DB_PASSWORD
- name: TABAYYUN_DATABASE_URL
  value: {{ printf "postgresql+psycopg://tabayyun_app:%s@%s-postgres:5432/tabayyun" "$(TABAYYUN_APP_DB_PASSWORD)" (include "tabayyun.fullname" .) | quote }}
{{- else }}
- name: TABAYYUN_DATABASE_URL
  valueFrom:
    secretKeyRef:
      name: {{ include "tabayyun.secretName" . }}
      key: TABAYYUN_DATABASE_URL
      optional: true
{{- end }}
{{- end -}}

{{/* Volumes of the api and the workers: cache, file drop (read-only), published files. */}}
{{- define "tabayyun.volumes" -}}
- name: cache
{{- if .Values.cache.existingClaim }}
  persistentVolumeClaim:
    claimName: {{ .Values.cache.existingClaim }}
{{- else }}
  emptyDir:
    sizeLimit: {{ .Values.cache.sizeLimit | quote }}
{{- end }}
- name: files
{{- if .Values.fileSources.existingClaim }}
  persistentVolumeClaim:
    claimName: {{ .Values.fileSources.existingClaim }}
{{- else }}
  emptyDir: {}
{{- end }}
- name: published
{{- if .Values.publish.enabled }}
  persistentVolumeClaim:
    claimName: {{ required "publish.existingClaim is required when publish.enabled" .Values.publish.existingClaim }}
{{- else }}
  emptyDir: {}
{{- end }}
{{- end -}}

{{- define "tabayyun.mounts" -}}
- name: cache
  mountPath: /data/cache
- name: files
  mountPath: /data/files
  readOnly: true
- name: published
  mountPath: /data/published
{{- end -}}

{{/* The plugin folder: mounted on the api (to list checks) and the plugin worker. */}}
{{- define "tabayyun.pluginVolume" -}}
- name: plugins
  persistentVolumeClaim:
    claimName: {{ required "pluginWorker.pluginsClaim is required when pluginWorker.enabled" .Values.pluginWorker.pluginsClaim }}
{{- end -}}
