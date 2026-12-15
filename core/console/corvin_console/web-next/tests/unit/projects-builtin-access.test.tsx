/**
 * ADR-2348: the built-in Corvin project has write access, but the backend denies the file tools every typed entry of its knowledge base
 * (builtin.kb_control_rules) - only notes and untyped files are editable, typed entries and every status change through kb.py as an
 * agent. The console must not say "the assistant may create and change files" for it. Driven by the API's `builtin` / `write_withheld`
 * fields, never by the project id.
 */
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { AccessBadge } from "@/pages/projects/badges";
import { KB_WRITE_SENTENCE, accessMeta, badgeLine, chatAccessSentence, engineOwnsEntries } from "@/pages/projects/roles";

const CORVIN = { id: "corvin", builtin: true, assistant_access: "write" as const, classification: "internal" as const };

describe("Corvin itself: what the assistant may do", () => {
  it("names notes and kb.py instead of claiming every file can be changed", () => {
    const s = chatAccessSentence(CORVIN);
    expect(s).toBe(KB_WRITE_SENTENCE);
    expect(s).not.toContain("may create and change files in the project");
    expect(s).toContain("notes");
    expect(s).toContain("only through the knowledge base's own engine (kb.py)");
    expect(s).toContain("every status");
  });
  it("is driven by the API's builtin flag, not by the id", () => {
    expect(engineOwnsEntries({ ...CORVIN, builtin: false })).toBe(false);
    expect(chatAccessSentence({ assistant_access: "write", builtin: true })).toBe(KB_WRITE_SENTENCE);
    expect(chatAccessSentence({ id: "corvin", assistant_access: "write" } as never)).toBe("The assistant may create and change files in the project.");
  });
  it("a user project keeps its own sentences", () => {
    expect(chatAccessSentence({ assistant_access: "write" })).toBe("The assistant may create and change files in the project.");
    expect(chatAccessSentence({ assistant_access: "read" })).toBe("The assistant can read the project but not change its files.");
    expect(badgeLine({ assistant_access: "write" })).toBe("Internal · can edit");
  });
  it("the badge and the one-line form say 'edits notes', with the full sentence on hover", () => {
    expect(badgeLine(CORVIN)).toBe("Internal · edits notes");
    expect(accessMeta(CORVIN).short).toBe("Edits notes");
    render(<AccessBadge access="write" subject={CORVIN} />);
    const b = screen.getByTestId("access-badge");
    expect(b.getAttribute("data-access")).toBe("write");
    expect(b.textContent).toContain("Edits notes");
    expect(b.getAttribute("title")).toContain("only through the knowledge base's own engine (kb.py)");
  });
  it("write withheld (its deny rules cannot be exact): read only, and why", () => {
    const w = { builtin: true, assistant_access: "read" as const, write_withheld: "write access is withheld: a name containing [ ] * ?" };
    expect(chatAccessSentence(w)).toBe("The assistant can read the knowledge base but not change its files: write access is withheld: a name containing [ ] * ?.");
    expect(badgeLine(w)).toBe("Internal · read only");
    expect(accessMeta(w).hint).toContain("write access is withheld");
  });
});
