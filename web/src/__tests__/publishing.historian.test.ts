import { describe, expect, it } from "vitest";
import { PUBLISH_ERROR_TEXT, failureWords, isHistorian, outcomeSentence, targetPlace } from "../publishing";
import { publication } from "./correctionsFake";

// Every code a publication to a historian target can fail with, and every refusal of the
// target form and of "Publish now" (spec 085).
const PUBLICATION_CODES = [
  "no_tag",
  "would_write_source",
  "tag_not_found",
  "not_writable",
  "history_update_unsupported",
  "rejected",
  "source_unreachable",
  "other_source",
  "unknown_source",
];
const FORM_CODES = ["unknown_source", "invalid_suffix", "invalid_tags", "no_mapping", "maps_to_source"];

describe("publishing.historian", () => {
  it("says every code of a historian target in words", () => {
    for (const code of [...PUBLICATION_CODES, ...FORM_CODES]) {
      const words = failureWords(code);
      expect(words, code).not.toBe(code);
      expect(words, code).toBe(PUBLISH_ERROR_TEXT[code]);
      expect(words.endsWith("."), code).toBe(true);
    }
    const target = { id: "t1", name: "PI corrected", type: "pi_web_api" as const };
    expect(outcomeSentence(publication({ status: "failed", error: "would_write_source", target }))).toBe(
      "Publishing to PI corrected failed: The tag to write is one a series is read from, so nothing was written. Change the target's suffix or tag map.",
    );
    expect(outcomeSentence(publication({ status: "failed", error: "tag_not_found", target }))).toBe(
      "Publishing to PI corrected failed: The tag to write does not exist in the historian. Tabayyun creates no tags; an administrator of the historian adds it.",
    );
    expect(failureWords("history_update_unsupported")).toBe("The OPC UA server or the node takes no history updates.");
  });

  it("says where a historian target writes", () => {
    expect(isHistorian("pi_web_api") && isHistorian("opc_ua")).toBe(true);
    expect(isHistorian("parquet") || isHistorian("sql_table")).toBe(false);
    const names = new Map([["s1", "Plant PI"]]);
    const pi = { type: "pi_web_api" as const, config: { source_id: "s1", suffix: ".CORR" } };
    expect(targetPlace(pi, names)).toBe("Source Plant PI · tag of a series with the suffix .CORR");
    // Before the sources are read nothing is said about the source's existence.
    expect(targetPlace(pi)).toBe("A source · tag of a series with the suffix .CORR");
    expect(targetPlace({ type: "opc_ua", config: { source_id: "gone", tags: { a: "ns=2;s=X" } } }, names)).toBe(
      "Its source no longer exists · 1 mapped tag",
    );
    expect(targetPlace({ type: "sql_table", config: {} })).toBe("Table published_samples");
    expect(targetPlace({ type: "parquet", config: { folder: "billing" } })).toBe("Folder billing");
  });
});
