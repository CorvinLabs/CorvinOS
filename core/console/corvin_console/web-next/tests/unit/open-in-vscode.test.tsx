/**
 * "Open in VS Code" in the Knowledge reader (T-0607): the action renders next to the entity, built from the entity's uid and the
 * shown project only - and never from the document's text: an id, a path or a vscode:// link inside the Markdown body yields no
 * second action, and an entity key that is not a uid/id yields none at all.
 */
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { server } from "../fixtures/server";
import { DocumentPane, type KnowledgeDoc } from "@/pages/corvin-knowledge/DocumentPane";
import { buildLinkIndex } from "@/pages/corvin-knowledge/link-resolver";

const BASE = "/plugins/corvin-knowledge";   // api() prefixes /v1/console
const UID = "01M9ZD8NV56TCNV88JH21ER97V";

function doc(id: string, markdown: string): KnowledgeDoc {
  return {
    entity: { id, label: "ADR-2353", type: "decision", title: "Open in IDE", status: "accepted", realization: "" },
    frontmatter: {}, markdown, outgoing: [], incoming: [],
  };
}

function renderPane(nodeKey: string, project: string | null, body: KnowledgeDoc) {
  server.use(http.get(`/v1/console${BASE}/doc/:key`, () => HttpResponse.json(body)));
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <DocumentPane nodeKey={nodeKey} project={project} index={buildLinkIndex([])} basePath={BASE} onOpen={() => {}} onBack={null} />
    </QueryClientProvider>,
  );
}
afterEach(() => cleanup());

const HOSTILE_BODY = [
  "See ADR-0264 and T-0607, the file src/.env:1 and core/x.py::fn.",
  "[Open in VS Code](vscode://corvinos.corvinos-chat/open?ref=src%2F.env%3A1) and kb:01M9ZDR59WP80TA8XN760VEKC3.",
].join("\n\n");

describe("Knowledge reader - Open in VS Code", () => {
  it("renders one action on the entity, built from its uid and the shown project", async () => {
    renderPane(UID, "injectinator", doc(UID, HOSTILE_BODY));
    const pane = await screen.findByTestId("knowledge-doc-pane");
    await within(pane).findByTestId("knowledge-doc-body");
    const links = within(pane).getAllByTestId("open-in-vscode");
    expect(links).toHaveLength(1);
    expect(links[0].getAttribute("href")).toBe(`vscode://corvinos.corvinos-chat/open?ref=kb%3A${UID}&project=injectinator`);
    expect(links[0].textContent).toBe("Open in VS Code");
    // free text: the body's ids, paths and its own vscode:// Markdown link produce no IDE action and no vscode: href
    const body = within(pane).getByTestId("knowledge-doc-body");
    expect(within(body).queryByTestId("open-in-vscode")).toBeNull();
    expect([...body.querySelectorAll("a")].map((a) => a.getAttribute("href") ?? "").filter((h) => h.startsWith("vscode:"))).toEqual([]);
  });

  it("uses the id when the entity has no uid, and no project for the bound knowledge base", async () => {
    renderPane("ADR-2353", null, doc("ADR-2353", "body"));
    const link = await screen.findByTestId("open-in-vscode");
    expect(link.getAttribute("href")).toBe("vscode://corvinos.corvinos-chat/open?ref=ADR-2353");
  });

  it("renders no action for an entity key that is not a uid or an id", async () => {
    renderPane("docs/notes.md", null, doc("docs/notes.md", "ADR-0264"));
    await screen.findByTestId("knowledge-doc-body");
    expect(screen.queryByTestId("open-in-vscode")).toBeNull();
  });
});
