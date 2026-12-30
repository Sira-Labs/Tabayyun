import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { configOf, valuesOf } from "../pages/sources/forms";
import { json, renderApp, stubFetch } from "./helpers";
import { OPC_ID, PI_ID, asRole, detail, history } from "./sourcesFake";

describe("SourceNew", () => {
  it("creates a PI Web API source and opens it", async () => {
    let body: unknown;
    stubFetch((url, init) => {
      if (url === "/api/sources" && init?.method === "POST") {
        body = JSON.parse(String(init.body));
        return json(detail(), 201);
      }
      if (url === `/api/sources/${PI_ID}`) return detail();
      if (url.startsWith(`/api/sources/${PI_ID}/fetches`)) return history();
      throw new Error(`unexpected ${url}`);
    });
    const user = userEvent.setup();
    const { router } = renderApp("/sources/new");
    await user.type(await screen.findByLabelText("Name"), "PI plant");
    await user.type(screen.getByLabelText("Base URL"), "https://pi.example.com/piwebapi");
    await user.type(screen.getByLabelText("Data server"), "\\\\PISRV01");
    await user.type(screen.getByLabelText("Poll interval (seconds, empty for none)"), "300");
    await user.click(screen.getByRole("button", { name: "Create source" }));
    await waitFor(() => expect(router.state.location.pathname).toBe(`/sources/${PI_ID}`));
    expect(body).toEqual({
      type: "pi_web_api",
      name: "PI plant",
      config: { base_url: "https://pi.example.com/piwebapi", data_server: "\\\\PISRV01", poll_interval_s: 300 },
    });
  });

  it("shows the server's field errors for an OPC UA source", async () => {
    let body: { config?: Record<string, unknown> } = {};
    stubFetch((url, init) => {
      if (url === "/api/sources" && init?.method === "POST") {
        body = JSON.parse(String(init.body));
        return json(
          { detail: "invalid_config", errors: [{ loc: ["endpoint_url"], msg: "Value error, must be an opc.tcp URL", type: "value_error" }] },
          422,
        );
      }
      throw new Error(`unexpected ${url}`);
    });
    const user = userEvent.setup();
    renderApp("/sources/new");
    await user.selectOptions(await screen.findByLabelText("Type"), "opc_ua");
    await user.type(screen.getByLabelText("Name"), "SCADA");
    await user.type(screen.getByLabelText("Endpoint URL"), "http://scada");
    await user.click(screen.getByRole("button", { name: "Create source" }));
    expect(await screen.findByText("endpoint_url: Value error, must be an opc.tcp URL")).toBeTruthy();
    expect(body.config).toEqual({ endpoint_url: "http://scada", security_policy: "Basic256Sha256", security_mode: "SignAndEncrypt" });
    void OPC_ID;
  });

  it("creates a file drop, with the long layout's columns only for a long layout", async () => {
    let body: unknown;
    stubFetch((url, init) => {
      if (url === "/api/sources" && init?.method === "POST") {
        body = JSON.parse(String(init.body));
        return json({ detail: "invalid_config", errors: [] }, 422);
      }
      throw new Error(`unexpected ${url}`);
    });
    const user = userEvent.setup();
    renderApp("/sources/new");
    await user.selectOptions(await screen.findByLabelText("Type"), "csv_dir");
    await user.type(screen.getByLabelText("Name"), "Drop");
    await user.type(screen.getByLabelText("Folder (under the server's file sources folder)"), "plant-a");
    expect(screen.getByLabelText("Series column")).toBeTruthy();
    await user.selectOptions(screen.getByLabelText("Layout"), "wide");
    expect(screen.queryByLabelText("Series column")).toBeNull();
    await user.type(screen.getByLabelText("CSV delimiter"), ";");
    await user.click(screen.getByLabelText("Also read subfolders"));
    await user.click(screen.getByRole("button", { name: "Create source" }));
    await waitFor(() =>
      expect(body).toEqual({
        type: "csv_dir",
        name: "Drop",
        config: { path: "plant-a", recursive: true, layout: "wide", ts_unit: "auto", delimiter: ";" },
      }),
    );
  });

  it("creates a ClickHouse source with its table, columns and quality map", async () => {
    let body: unknown;
    stubFetch((url, init) => {
      if (url === "/api/sources" && init?.method === "POST") {
        body = JSON.parse(String(init.body));
        return json({ detail: "invalid_config", errors: [{ loc: ["table"], msg: "Value error, must be a plain identifier: letters, digits and _, not starting with a digit", type: "value_error" }] }, 422);
      }
      throw new Error(`unexpected ${url}`);
    });
    const user = userEvent.setup();
    renderApp("/sources/new");
    await user.selectOptions(await screen.findByLabelText("Type"), "clickhouse");
    expect((screen.getByLabelText("Type") as HTMLSelectElement).selectedOptions[0]?.textContent).toBe("ClickHouse");
    await user.type(screen.getByLabelText("Name"), "Lake");
    await user.type(screen.getByLabelText("URL of the HTTP interface"), "https://ch.example.com:8443");
    await user.type(screen.getByLabelText("Database"), "plant");
    await user.type(screen.getByLabelText("Table (one row per point and instant)"), "obs ervations");
    await user.type(screen.getByLabelText("Point column"), "point");
    await user.type(screen.getByLabelText("Timestamp column"), "ts");
    await user.type(screen.getByLabelText("Value column"), "value");
    await user.type(screen.getByLabelText("Quality column (optional)"), "quality");
    const map = screen.getByLabelText("Quality values (JSON: value to good, uncertain, bad or estimated; optional)");
    await user.click(map);
    await user.paste('{"192": "good", "0": "bad"}');
    await user.click(screen.getByRole("button", { name: "Create source" }));
    expect(await screen.findByText("table: Value error, must be a plain identifier: letters, digits and _, not starting with a digit")).toBeTruthy();
    expect(body).toEqual({
      type: "clickhouse",
      name: "Lake",
      config: {
        url: "https://ch.example.com:8443",
        database: "plant",
        table: "obs ervations",
        point_column: "point",
        ts_column: "ts",
        value_column: "value",
        quality_column: "quality",
        quality_map: { "192": "good", "0": "bad" },
      },
    });
  });

  it("refuses a quality map that is not JSON without a request", async () => {
    const fetch = stubFetch(() => {
      throw new Error("no request expected");
    });
    const user = userEvent.setup();
    renderApp("/sources/new");
    await user.selectOptions(await screen.findByLabelText("Type"), "clickhouse");
    await user.type(screen.getByLabelText("Name"), "Lake");
    for (const label of ["URL of the HTTP interface", "Database", "Table (one row per point and instant)", "Point column", "Timestamp column", "Value column"]) {
      await user.type(screen.getByLabelText(label), "x");
    }
    await user.type(screen.getByLabelText("Quality values (JSON: value to good, uncertain, bad or estimated; optional)"), "192=good");
    await user.click(screen.getByRole("button", { name: "Create source" }));
    expect(await screen.findByText("The config is not valid JSON.")).toBeTruthy();
    expect(fetch.mock.calls.some(([u]) => String(u) === "/api/sources")).toBe(false);
  });

  it("creates a Cognite Data Fusion source, with scopes as a list only when given", async () => {
    const bodies: { config: Record<string, unknown> }[] = [];
    stubFetch((url, init) => {
      if (url === "/api/sources" && init?.method === "POST") {
        bodies.push(JSON.parse(String(init.body)));
        return json({ detail: "invalid_config", errors: [] }, 422);
      }
      throw new Error(`unexpected ${url}`);
    });
    const user = userEvent.setup();
    renderApp("/sources/new");
    await user.selectOptions(await screen.findByLabelText("Type"), "cognite");
    await user.type(screen.getByLabelText("Name"), "CDF");
    await user.type(screen.getByLabelText("Cluster URL"), "https://api.cognitedata.com");
    await user.type(screen.getByLabelText("Project"), "plant-a");
    await user.type(screen.getByLabelText("Token URL of the identity provider"), "https://login.example.com/t/oauth2/v2.0/token");
    await user.click(screen.getByRole("button", { name: "Create source" }));
    await waitFor(() => expect(bodies).toHaveLength(1));
    expect(bodies[0]?.config).toEqual({ base_url: "https://api.cognitedata.com", project: "plant-a", token_url: "https://login.example.com/t/oauth2/v2.0/token" });
    await user.type(screen.getByLabelText("Scopes (optional, separated by spaces)"), "api://cdf/.default  api://cdf/read,write");
    await user.click(screen.getByRole("button", { name: "Create source" }));
    await waitFor(() => expect(bodies).toHaveLength(2));
    // Scopes are separated by whitespace only: a comma is part of a scope.
    expect(bodies[1]?.config.scopes).toEqual(["api://cdf/.default", "api://cdf/read,write"]);
    // And back: what the server stores comes up in the form as it was, and leaves it unchanged.
    const stored = { ...bodies[1]?.config };
    const shown = valuesOf("cognite", stored);
    expect(shown.scopes).toBe("api://cdf/.default api://cdf/read,write");
    expect(configOf("cognite", shown, stored)).toEqual(stored);
  });

  it("creates an AWS IoT SiteWise source from a region", async () => {
    let body: unknown;
    stubFetch((url, init) => {
      if (url === "/api/sources" && init?.method === "POST") {
        body = JSON.parse(String(init.body));
        return json({ detail: "invalid_config", errors: [] }, 422);
      }
      throw new Error(`unexpected ${url}`);
    });
    const user = userEvent.setup();
    renderApp("/sources/new");
    await user.selectOptions(await screen.findByLabelText("Type"), "sitewise");
    await user.type(screen.getByLabelText("Name"), "SiteWise");
    await user.type(screen.getByLabelText("AWS region"), "eu-central-1");
    await user.type(screen.getByLabelText("Poll interval (seconds, empty for none)"), "600");
    await user.click(screen.getByRole("button", { name: "Create source" }));
    await waitFor(() => expect(body).toEqual({ type: "sitewise", name: "SiteWise", config: { region: "eu-central-1", poll_interval_s: 600 } }));
  });

  it("refuses invalid synthetic JSON without a request", async () => {
    const fetch = stubFetch(() => {
      throw new Error("no request expected");
    });
    const user = userEvent.setup();
    renderApp("/sources/new");
    await user.selectOptions(await screen.findByLabelText("Type"), "synthetic");
    await user.type(screen.getByLabelText("Name"), "demo");
    const box = screen.getByLabelText("Config (JSON)");
    await user.clear(box);
    await user.type(box, "{{not json");
    await user.click(screen.getByRole("button", { name: "Create source" }));
    expect(await screen.findByText("The config is not valid JSON.")).toBeTruthy();
    expect(fetch.mock.calls.some(([u]) => String(u) === "/api/sources")).toBe(false);
  });

  it("tells editors only admins create sources", async () => {
    stubFetch(() => ({}), asRole("editor"));
    renderApp("/sources/new");
    expect(await screen.findByText("Only workspace admins create sources.")).toBeTruthy();
  });
});
