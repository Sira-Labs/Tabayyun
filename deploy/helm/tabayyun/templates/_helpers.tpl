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

{{/* No appVersion default: the chart passes the database passwords as
TABAYYUN_DATABASE_PASSWORD / TABAYYUN_MIGRATION_DATABASE_PASSWORD, which published images up to
v0.6.13 do not read (spec 053). A default install must name an image that does. */}}
{{- define "tabayyun.apiImage" -}}
{{- if .Values.api.digest -}}
{{ .Values.api.repository }}@{{ .Values.api.digest }}
{{- else if .Values.api.tag -}}
{{ .Values.api.repository }}:{{ .Values.api.tag }}
{{- else -}}
{{ fail "api.tag or api.digest is required: the chart passes the database passwords as TABAYYUN_DATABASE_PASSWORD and TABAYYUN_MIGRATION_DATABASE_PASSWORD, which published images up to v0.6.13 do not read. Name an image that includes them (spec 053)." }}
{{- end -}}
{{- end -}}

{{- define "tabayyun.webImage" -}}
{{- if .Values.web.digest -}}
{{ .Values.web.repository }}@{{ .Values.web.digest }}
{{- else if .Values.web.tag -}}
{{ .Values.web.repository }}:{{ .Values.web.tag }}
{{- else -}}
{{ fail "web.tag or web.digest is required: name the web image of the same release as the api." }}
{{- end -}}
{{- end -}}

{{- define "tabayyun.secretName" -}}
{{- required "existingSecret is required: name a Secret holding the environment of deploy/.env.example (POSTGRES_PASSWORD, TABAYYUN_APP_DB_PASSWORD, ...)" .Values.existingSecret -}}
{{- end -}}

{{/* Both database URLs of the api: the table owner's migration URL and the app login's. The
passwords come from the Secret as named keys and are percent-encoded into the URLs by the app
(SQLAlchemy), so values with `@` or `/` parse; Kubernetes would not encode a `$(VAR)`.
Each password key is named explicitly so a Secret missing one fails the pod naming the key. */}}
{{- define "tabayyun.databaseEnv" -}}
{{- if .Values.postgres.enabled }}
- name: POSTGRES_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "tabayyun.secretName" . }}
      key: POSTGRES_PASSWORD
- name: TABAYYUN_MIGRATION_DATABASE_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "tabayyun.secretName" . }}
      key: POSTGRES_PASSWORD
- name: TABAYYUN_MIGRATION_DATABASE_URL
  value: {{ printf "postgresql+psycopg://tabayyun@%s-postgres:5432/tabayyun" (include "tabayyun.fullname" .) | quote }}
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

{{/* The app login's URL: the api and the workers. Only the api gets the owner's migration URL.
The password arrives in TABAYYUN_DATABASE_PASSWORD and the app encodes it into the URL. */}}
{{- define "tabayyun.databaseUrlEnv" -}}
{{- if .Values.postgres.enabled }}
- name: TABAYYUN_DATABASE_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "tabayyun.secretName" . }}
      key: TABAYYUN_APP_DB_PASSWORD
- name: TABAYYUN_DATABASE_URL
  value: {{ printf "postgresql+psycopg://tabayyun_app@%s-postgres:5432/tabayyun" (include "tabayyun.fullname" .) | quote }}
{{- else }}
- name: TABAYYUN_DATABASE_URL
  valueFrom:
    secretKeyRef:
      name: {{ include "tabayyun.secretName" . }}
      key: TABAYYUN_DATABASE_URL
      optional: true
{{- end }}
{{- end -}}

{{/* The Secret keys the workers read: explicit imports instead of envFrom, because the same
Secret also holds the api-only owner URL and the database passwords. All optional: a Secret of
deploy/.env.example carries them, a partial one leaves the setting unset as envFrom did. */}}
{{- define "tabayyun.workerSecrets" -}}
{{- $secret := include "tabayyun.secretName" . -}}
{{- $keys := list
  "TABAYYUN_LOG_LEVEL"
  "TABAYYUN_LOG_FORMAT"
  "TABAYYUN_SESSION_SECRET"
  "TABAYYUN_AUTH_MODE"
  "TABAYYUN_PUBLIC_URL"
  "TABAYYUN_WORKER_CONCURRENCY"
  "TABAYYUN_NODE_NAME"
  "TABAYYUN_WORKER_STALLED_AFTER_S"
  "TABAYYUN_RUN_PARTITIONS"
  "TABAYYUN_QUEUE_UNSERVED_AFTER_S"
  "TABAYYUN_DB_POOL_SIZE"
  "TABAYYUN_DB_POOL_MAX_OVERFLOW"
  "TABAYYUN_TIMESCALE"
  "TABAYYUN_OIDC_ISSUER"
  "TABAYYUN_OIDC_CLIENT_ID"
  "TABAYYUN_OIDC_CLIENT_SECRET"
  "TABAYYUN_ADMIN_EMAIL"
  "TABAYYUN_SIGN_IN_METHODS"
  "TABAYYUN_SESSION_IDLE"
  "TABAYYUN_SESSION_ABSOLUTE"
  "TABAYYUN_INVITATION_TTL"
  "TABAYYUN_SMTP_HOST"
  "TABAYYUN_SMTP_PORT"
  "TABAYYUN_SMTP_STARTTLS"
  "TABAYYUN_SMTP_FROM"
  "TABAYYUN_SMTP_USERNAME"
  "TABAYYUN_SMTP_PASSWORD"
  "TABAYYUN_MASTER_KEY"
  "TABAYYUN_MASTER_KEY_PREVIOUS"
  "TABAYYUN_CONNECTOR_ALLOWED_NETWORKS"
  "TABAYYUN_CONNECTOR_ALLOW_PUBLIC"
  "TABAYYUN_RUN_FETCH_BUDGET_S"
  "TABAYYUN_CHART_MAX_ROWS"
  "TABAYYUN_BASELINE_MAX_ROWS"
  "TABAYYUN_CORRECTION_MAX_ROWS"
  "TABAYYUN_PLUGIN_SANDBOX"
  "TABAYYUN_PLUGIN_MEMORY_MB"
  "TABAYYUN_PLUGIN_CPU_S"
  "TABAYYUN_PLUGIN_TIMEOUT_S"
  "TABAYYUN_PUBLISH_MAX_ROWS"
  "TABAYYUN_EXPORT_MAX_ROWS"
  "TABAYYUN_SUGGESTION_WINDOW_DAYS"
  "TABAYYUN_SUGGESTION_MIN_SIGNALS"
  "TABAYYUN_SHARE_LINK_TTL"
  "TABAYYUN_SHARE_LINK_MAX_TTL"
  "TABAYYUN_API_TOKEN_DEFAULT_DAYS"
  "TABAYYUN_API_TOKEN_MAX_DAYS"
  "TABAYYUN_EMBED_MAX_SECONDS"
  "TABAYYUN_AUDIT_RETENTION_DAYS"
  "TABAYYUN_LICENCE_PUBLIC_KEYS"
  "TABAYYUN_LICENCE_FILE"
  "TABAYYUN_LICENCE"
  "TABAYYUN_LICENCE_GRACE_DAYS"
  "TABAYYUN_EXPLORER_ENABLED"
  "TABAYYUN_EXPLORER_TIMEOUT_S"
  "TABAYYUN_EXPLORER_MAX_INPUT_ROWS"
  "TABAYYUN_EXPLORER_MAX_RESULT_ROWS"
  "TABAYYUN_EXPLORER_MEMORY_MB"
  "TABAYYUN_EXPLORER_MAX_CONCURRENT"
  "TABAYYUN_RATE_LIMITS"
  "TABAYYUN_CACHE_URL"
  "TABAYYUN_S3_ENDPOINT"
  "TABAYYUN_S3_REGION"
  "TABAYYUN_S3_ACCESS_KEY_ID"
  "TABAYYUN_S3_SECRET_ACCESS_KEY"
  "TABAYYUN_S3_ALLOW_HTTP"
-}}
{{- range $key := $keys }}
- name: {{ $key }}
  valueFrom:
    secretKeyRef:
      name: {{ $secret }}
      key: {{ $key }}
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
