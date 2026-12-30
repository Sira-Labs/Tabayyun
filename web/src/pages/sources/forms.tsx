// The config and credentials forms of the sources pages (spec 024). Config forms keep the keys
// they do not show; credentials forms are write-only and never filled from the server.
import { useState, type FormEvent, type ReactNode } from "react";
import { ApiError } from "../../api";
import { buttonClass } from "../../components/Brand";
import type { ConnectorType, FieldError } from "../../sources";
import { inputClass, selectClass } from "../admin/ui";

// `list`: words separated by whitespace, sent as an array (an OAuth scope may hold a comma). `json`: a JSON object in a box.
type FieldKind = "text" | "textarea" | "number" | "select" | "checkbox" | "list" | "json";
type FieldSpec = {
  key: string;
  label: string;
  kind: FieldKind;
  required?: boolean;
  options?: string[];
  hint?: string;
  /** Shown only while another field has this value (spec 026: the long layout's columns). */
  when?: { key: string; value: string };
};
export type FieldValues = Record<string, string | boolean>;

const POLL = { key: "poll_interval_s", label: "Poll interval (seconds, empty for none)", kind: "number" } as const;
const LONG = { key: "layout", value: "long" };

/** Whether a field shows for the current values. */
export function shown(field: FieldSpec, values: FieldValues): boolean {
  return !field.when || values[field.when.key] === field.when.value;
}

export const CONFIG_FIELDS: Record<Exclude<ConnectorType, "synthetic">, FieldSpec[]> = {
  pi_web_api: [
    { key: "base_url", label: "Base URL", kind: "text", required: true, hint: "https://host/piwebapi" },
    { key: "data_server", label: "Data server", kind: "text", required: true, hint: "\\\\PISRV01" },
    { key: "asset_database", label: "AF database (optional)", kind: "text", hint: "\\\\AFSRV01\\Plant" },
    { key: "ca_pem", label: "Certificate authority (PEM, optional)", kind: "textarea" },
    POLL,
  ],
  opc_ua: [
    { key: "endpoint_url", label: "Endpoint URL", kind: "text", required: true, hint: "opc.tcp://host:4840" },
    {
      key: "security_policy",
      label: "Security policy",
      kind: "select",
      options: ["Basic256Sha256", "Aes128_Sha256_RsaOaep", "Aes256_Sha256_RsaPss", "None"],
    },
    { key: "security_mode", label: "Security mode", kind: "select", options: ["SignAndEncrypt", "Sign"] },
    { key: "allow_insecure", label: "Allow an unencrypted connection (policy None)", kind: "checkbox" },
    { key: "server_certificate_sha256", label: "Server certificate SHA-256", kind: "text" },
    { key: "browse_root", label: "Browse root (optional)", kind: "text", hint: "i=85" },
    POLL,
  ],
  clickhouse: [
    { key: "url", label: "URL of the HTTP interface", kind: "text", required: true, hint: "https://host:8443" },
    { key: "database", label: "Database", kind: "text", required: true, hint: "plant" },
    { key: "table", label: "Table (one row per point and instant)", kind: "text", required: true, hint: "observations" },
    { key: "point_column", label: "Point column", kind: "text", required: true, hint: "point" },
    { key: "ts_column", label: "Timestamp column", kind: "text", required: true, hint: "ts" },
    { key: "value_column", label: "Value column", kind: "text", required: true, hint: "value" },
    { key: "quality_column", label: "Quality column (optional)", kind: "text" },
    { key: "quality_map", label: "Quality values (JSON: value to good, uncertain, bad or estimated; optional)", kind: "json", hint: '{"192": "good", "0": "bad"}' },
    { key: "query_timeout_s", label: "Query timeout (seconds)", kind: "number", hint: "60" },
    POLL,
  ],
  cognite: [
    { key: "base_url", label: "Cluster URL", kind: "text", required: true, hint: "https://api.cognitedata.com" },
    { key: "project", label: "Project", kind: "text", required: true },
    { key: "token_url", label: "Token URL of the identity provider", kind: "text", required: true, hint: "https://login.microsoftonline.com/<tenant>/oauth2/v2.0/token" },
    { key: "scopes", label: "Scopes (optional, separated by spaces)", kind: "list", hint: "https://api.cognitedata.com/.default" },
    POLL,
  ],
  sitewise: [
    { key: "region", label: "AWS region", kind: "text", required: true, hint: "eu-central-1" },
    { key: "api_endpoint_url", label: "Control plane endpoint (optional, a VPC endpoint)", kind: "text" },
    { key: "data_endpoint_url", label: "Data plane endpoint (optional, a VPC endpoint)", kind: "text" },
    POLL,
  ],
  csv_dir: [
    { key: "path", label: "Folder (under the server's file sources folder)", kind: "text", required: true, hint: "plant-a/exports" },
    { key: "pattern", label: "File name pattern (optional)", kind: "text", hint: "*.csv" },
    { key: "recursive", label: "Also read subfolders", kind: "checkbox" },
    { key: "layout", label: "Layout", kind: "select", options: ["long", "wide"] },
    { key: "ts_column", label: "Timestamp column", kind: "text", hint: "ts" },
    { key: "ts_unit", label: "Epoch unit", kind: "select", options: ["auto", "s", "ms", "us", "ns"] },
    { key: "series_column", label: "Series column", kind: "text", hint: "series", when: LONG },
    { key: "value_column", label: "Value column", kind: "text", hint: "value", when: LONG },
    { key: "quality_column", label: "Quality column (optional)", kind: "text", when: LONG },
    { key: "delimiter", label: "CSV delimiter", kind: "text", hint: "," },
    { key: "settle_s", label: "Settle time (seconds a file must be unchanged)", kind: "number", hint: "60" },
    { key: "max_file_mb", label: "Largest file (MB)", kind: "number", hint: "256" },
    POLL,
  ],
};

/** Form values of a config, for the fields of its type. */
export function valuesOf(type: string, config: Record<string, unknown>): FieldValues {
  if (type === "synthetic" || !(type in CONFIG_FIELDS)) return { json: JSON.stringify(config, null, 2) };
  const out: FieldValues = {};
  for (const field of CONFIG_FIELDS[type as keyof typeof CONFIG_FIELDS]) {
    const value = config[field.key];
    if (field.kind === "checkbox") out[field.key] = value === true;
    else if (field.kind === "list") out[field.key] = Array.isArray(value) ? value.join(" ") : "";
    else if (field.kind === "json") out[field.key] = value !== undefined && value !== null ? JSON.stringify(value) : "";
    else if (value !== undefined && value !== null) out[field.key] = String(value);
    else if (field.kind === "select") out[field.key] = field.options?.[0] ?? "";
    else out[field.key] = "";
  }
  return out;
}

/** A config from form values; keys the form does not show are kept from `previous`.
 * Throws a SyntaxError for invalid JSON (a synthetic config, or a `json` field). */
export function configOf(type: string, values: FieldValues, previous: Record<string, unknown> = {}): Record<string, unknown> {
  if (type === "synthetic" || !(type in CONFIG_FIELDS)) return JSON.parse(String(values.json ?? "{}")) as Record<string, unknown>;
  const out: Record<string, unknown> = { ...previous };
  for (const field of CONFIG_FIELDS[type as keyof typeof CONFIG_FIELDS]) {
    const value = values[field.key];
    delete out[field.key];
    if (field.kind === "checkbox") {
      if (value === true) out[field.key] = true;
    } else if (field.kind === "list") {
      const items = String(value ?? "").split(/\s+/).filter((item) => item !== "");
      if (items.length > 0) out[field.key] = items;
    } else if (field.kind === "json") {
      if (String(value ?? "").trim() !== "") out[field.key] = JSON.parse(String(value)) as unknown;
    } else if (typeof value === "string" && value.trim() !== "") {
      out[field.key] = field.kind === "number" ? Number(value) : field.kind === "textarea" ? value : value.trim();
    }
  }
  return out;
}

/** The field errors of an `invalid_config` or `invalid_credentials` answer, as lines. */
export function fieldErrors(error: unknown): string[] {
  if (!(error instanceof ApiError)) return [];
  const errors = (error.body as { errors?: FieldError[] } | null)?.errors;
  return (errors ?? []).map((e) => `${e.loc.filter((p) => p !== "body").join(".") || "config"}: ${e.msg}`);
}

/** A labelled field. */
function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label className="flex flex-col gap-1 text-sm">{label}{children}</label>;
}

/** The config fields of a type (or the JSON box of a synthetic source), controlled. */
export function ConfigFields({
  type,
  values,
  onChange,
}: {
  type: string;
  values: FieldValues;
  onChange: (values: FieldValues) => void;
}) {
  const set = (key: string, value: string | boolean) => onChange({ ...values, [key]: value });
  if (type === "synthetic" || !(type in CONFIG_FIELDS)) {
    return (
      <Field label="Config (JSON)">
        <textarea
          className={`${inputClass} min-h-40 font-mono text-xs`}
          value={String(values.json ?? "")}
          onChange={(e) => set("json", e.target.value)}
        />
      </Field>
    );
  }
  return (
    <div className="grid gap-3 sm:grid-cols-2">
      {CONFIG_FIELDS[type as keyof typeof CONFIG_FIELDS].filter((field) => shown(field, values)).map((field) => {
        const value = values[field.key];
        if (field.kind === "checkbox") {
          return (
            <label key={field.key} className="flex items-center gap-2 text-sm sm:col-span-2">
              <input type="checkbox" checked={value === true} onChange={(e) => set(field.key, e.target.checked)} />
              {field.label}
            </label>
          );
        }
        if (field.kind === "select") {
          return (
            <Field key={field.key} label={field.label}>
              <select className={selectClass} value={String(value ?? "")} onChange={(e) => set(field.key, e.target.value)}>
                {field.options?.map((o) => (
                  <option key={o} value={o}>
                    {o}
                  </option>
                ))}
              </select>
            </Field>
          );
        }
        if (field.kind === "json") {
          return (
            <label key={field.key} className="flex flex-col gap-1 text-sm sm:col-span-2">
              {field.label}
              <textarea
                className={`${inputClass} min-h-16 font-mono text-xs`}
                placeholder={field.hint}
                value={String(value ?? "")}
                onChange={(e) => set(field.key, e.target.value)}
              />
            </label>
          );
        }
        if (field.kind === "textarea") {
          return (
            <label key={field.key} className="flex flex-col gap-1 text-sm sm:col-span-2">
              {field.label}
              <textarea
                className={`${inputClass} min-h-24 font-mono text-xs`}
                value={String(value ?? "")}
                onChange={(e) => set(field.key, e.target.value)}
              />
            </label>
          );
        }
        return (
          <Field key={field.key} label={field.label}>
            <input
              className={inputClass}
              required={field.required}
              type={field.kind === "number" ? "number" : "text"}
              placeholder={field.hint}
              value={String(value ?? "")}
              onChange={(e) => set(field.key, e.target.value)}
            />
          </Field>
        );
      })}
    </div>
  );
}

/** A list of the server's field errors under a form. */
export function FieldErrorList({ error }: { error: unknown }) {
  const lines = fieldErrors(error);
  if (lines.length === 0) return null;
  return (
    <ul className="list-inside list-disc text-sm text-red-700 dark:text-red-400">
      {lines.map((line) => (
        <li key={line}>{line}</li>
      ))}
    </ul>
  );
}

type Credentials = Record<string, unknown>;
type SecretField = { key: string; label: string; secret: boolean; optional?: boolean };

/** The credentials of the types that take a fixed set of fields, without a kind (spec 092). */
export const SECRET_FIELDS: Record<string, SecretField[]> = {
  clickhouse: [
    { key: "username", label: "User", secret: false },
    { key: "password", label: "Password", secret: true },
  ],
  cognite: [
    { key: "client_id", label: "Client ID", secret: false },
    { key: "client_secret", label: "Client secret", secret: true },
  ],
  sitewise: [
    { key: "access_key_id", label: "Access key ID", secret: false },
    { key: "secret_access_key", label: "Secret access key", secret: true },
    { key: "session_token", label: "Session token (optional, for temporary credentials)", secret: true, optional: true },
  ],
};

/** A write-only form of the fields in `SECRET_FIELDS`; it is emptied after every submit. */
function SecretFieldsForm({ fields, onSubmit, pending }: { fields: SecretField[]; onSubmit: (payload: Credentials) => void; pending: boolean }) {
  const [values, setValues] = useState<Record<string, string>>({});
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const payload: Credentials = {};
    for (const field of fields) {
      const value = values[field.key] ?? "";
      if (value !== "" || !field.optional) payload[field.key] = value;
    }
    onSubmit(payload);
    setValues({});
  };
  return (
    <form onSubmit={submit} className="space-y-3" aria-label="Credentials">
      <div className="grid gap-3 sm:grid-cols-2">
        {fields.map((field) => (
          <label key={field.key} className="flex flex-col gap-1 text-sm">
            {field.label}
            <input
              required={!field.optional}
              type={field.secret ? "password" : "text"}
              className={inputClass}
              autoComplete={field.secret ? "new-password" : "off"}
              value={values[field.key] ?? ""}
              onChange={(e) => setValues({ ...values, [field.key]: e.target.value })}
            />
          </label>
        ))}
      </div>
      <button type="submit" className={buttonClass} disabled={pending}>
        Save credentials
      </button>
    </form>
  );
}

/** The credentials of a source as a write-only form; `onSubmit` gets the payload and resolves
 * when it is stored. PI Web API and OPC UA choose a kind; the others have fixed fields. */
export function CredentialsForm(props: { type: string; onSubmit: (payload: Credentials) => void; pending: boolean }) {
  const fields = SECRET_FIELDS[props.type];
  if (fields) return <SecretFieldsForm fields={fields} onSubmit={props.onSubmit} pending={props.pending} />;
  return <KindCredentialsForm {...props} />;
}

function KindCredentialsForm({
  type,
  onSubmit,
  pending,
}: {
  type: string;
  onSubmit: (payload: Credentials) => void;
  pending: boolean;
}) {
  const [kind, setKind] = useState(type === "opc_ua" ? "anonymous" : "basic");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [token, setToken] = useState("");
  const [ownCert, setOwnCert] = useState(false);
  const [certificate, setCertificate] = useState("");
  const [key, setKey] = useState("");
  const kinds = type === "opc_ua" ? ["anonymous", "username"] : ["basic", "bearer"];

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const payload: Credentials = { kind };
    if (kind === "basic" || kind === "username") Object.assign(payload, { username, password });
    if (kind === "bearer") payload.token = token;
    if (type === "opc_ua" && ownCert) Object.assign(payload, { client_certificate_pem: certificate, client_private_key_pem: key });
    onSubmit(payload);
    setPassword("");
    setToken("");
    setKey("");
  };

  return (
    <form onSubmit={submit} className="space-y-3" aria-label="Credentials">
      <label className="flex flex-col gap-1 text-sm">
        Kind
        <select className={selectClass} value={kind} onChange={(e) => setKind(e.target.value)}>
          {kinds.map((k) => (
            <option key={k} value={k}>
              {k}
            </option>
          ))}
        </select>
      </label>
      {(kind === "basic" || kind === "username") && (
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="flex flex-col gap-1 text-sm">
            Username
            <input required className={inputClass} autoComplete="off" value={username} onChange={(e) => setUsername(e.target.value)} />
          </label>
          <label className="flex flex-col gap-1 text-sm">
            Password
            <input
              required
              type="password"
              className={inputClass}
              autoComplete="new-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </label>
        </div>
      )}
      {kind === "bearer" && (
        <label className="flex flex-col gap-1 text-sm">
          Token
          <input required type="password" className={inputClass} autoComplete="off" value={token} onChange={(e) => setToken(e.target.value)} />
        </label>
      )}
      {type === "opc_ua" && (
        <>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={ownCert} onChange={(e) => setOwnCert(e.target.checked)} />
            Use our own client certificate (otherwise Tabayyun generates one)
          </label>
          {ownCert && (
            <div className="grid gap-3 sm:grid-cols-2">
              <label className="flex flex-col gap-1 text-sm">
                Client certificate (PEM)
                <textarea required className={`${inputClass} min-h-24 font-mono text-xs`} value={certificate} onChange={(e) => setCertificate(e.target.value)} />
              </label>
              <label className="flex flex-col gap-1 text-sm">
                Private key (PEM, unencrypted)
                <textarea required className={`${inputClass} min-h-24 font-mono text-xs`} value={key} onChange={(e) => setKey(e.target.value)} />
              </label>
            </div>
          )}
        </>
      )}
      <button type="submit" className={buttonClass} disabled={pending}>
        Save credentials
      </button>
    </form>
  );
}
