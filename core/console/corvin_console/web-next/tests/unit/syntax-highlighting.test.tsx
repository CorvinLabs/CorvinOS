/**
 * Syntax highlighting in the chat's tool cards, diffs and every Markdown view.
 * Rendered through the real components, not by calling the grammar directly.
 */
import { describe, expect, it } from "vitest";
import { fireEvent, render } from "@testing-library/react";
import { Markdown } from "@/components/markdown";
import { HighlightedCode, MAX_HIGHLIGHT_CHARS } from "@/components/highlighted-code";
import { ToolUseCard } from "@/pages/chat";

const texts = (root: Element, cls: string) =>
  Array.from(root.querySelectorAll(`.${cls}`)).map((e) => e.textContent);
const bash = (code: string) => render(<HighlightedCode code={code} language="bash" />).container;

describe("shell grammar", () => {
  it("colours commands, options, strings, variables and paths", () => {
    const c = bash('git log --oneline -n 5 | grep "fix $USER" > /tmp/out.txt && ./run.sh');
    expect(texts(c, "hljs-title")).toEqual(["git", "grep", "./run.sh"]);
    expect(texts(c, "hljs-option")).toEqual(["--oneline", "-n"]);
    expect(texts(c, "hljs-variable")).toEqual(["$USER"]);
    expect(texts(c, "hljs-string")).toEqual(['"fix $USER"', "/tmp/out.txt"]);
  });

  it("finds commands after assignments, keywords, substitutions and wrappers", () => {
    const c = bash("CI=1 npm test; for f in a b; do wc $f; done\nx=$(date +%s)\nls | xargs rm -f");
    expect(texts(c, "hljs-title")).toEqual(["npm", "wc", "date", "ls", "xargs", "rm"]);
    expect(texts(c, "hljs-keyword")).toEqual(["for", "in", "do", "done"]);
  });

  it("treats a quoted heredoc body as text and resumes after its terminator", () => {
    const c = bash("cat <<'EOF'\nimport os\nrm -rf x\nEOF\necho done");
    expect(texts(c, "hljs-title")).toEqual(["cat", "echo"]);
  });

  it("does not take a continued argument for a command", () => {
    expect(texts(bash("cp a \\\n  b"), "hljs-title")).toEqual(["cp"]);
  });

  it("never changes the text", () => {
    for (const code of ["a <<< b", "case $x in\n a) ls;;\nesac", "echo $((1+2)) `id` \"$(ls \"a b\")\" # c", "<b>&amp;</b>", "x='", "(cd a && ls)"]) {
      expect(bash(code).textContent).toBe(code);
    }
  });

  it("handles a long blob quickly and shows oversized text plain", () => {
    const blob = "echo " + "a".repeat(MAX_HIGHLIGHT_CHARS - 10);
    const t0 = performance.now();
    expect(bash(blob).textContent).toBe(blob);
    expect(performance.now() - t0).toBeLessThan(1500);
    const c = bash("echo " + "a".repeat(MAX_HIGHLIGHT_CHARS));
    expect(c.querySelector("[class^=hljs-]")).toBeNull();
  });
});

describe("tool cards", () => {
  it("highlights a Bash command in the summary and, opened, with its real line breaks", () => {
    const command = "npm run build\ngit status";
    const { container } = render(
      <ToolUseCard part={{ kind: "tool", name: "Bash", input: { command, description: "Build" }, id: "t" }} />,
    );
    expect(texts(container, "hljs-title")).toContain("npm");
    fireEvent.click(container.querySelector("button")!);
    expect(container.querySelector('[data-testid="tool-command"]')!.textContent).toBe(command);
    expect(texts(container.querySelector('[data-testid="tool-input"]')!, "hljs-attr")).toEqual(['"description"']);
  });

  it("uses the PowerShell grammar for the PowerShell tool", () => {
    const { container } = render(
      <ToolUseCard part={{ kind: "tool", name: "PowerShell", input: { command: "Get-ChildItem $env:TEMP" }, id: "t" }} />,
    );
    expect(container.querySelector(".language-powershell .hljs-built_in")!.textContent).toBe("Get-ChildItem");
  });

  it("highlights other tools' parameters as JSON", () => {
    const { container } = render(<ToolUseCard part={{ kind: "tool", name: "Grep", input: { pattern: "x" }, id: "t" }} />);
    fireEvent.click(container.querySelector("button")!);
    expect(texts(container, "hljs-attr")).toEqual(['"pattern"']);
  });

  it("highlights diff code by file type, also per file in a Bash diff", () => {
    const { container, unmount } = render(
      <ToolUseCard part={{ kind: "tool", name: "Edit", input: { file_path: "C:\\p\\f.py" }, id: "t", diff: "@@ -1 +1 @@\n-x = 1\n+def f():" }} />,
    );
    const add = container.querySelector('[data-diff="add"]')!;
    expect(add.textContent).toBe("+def f():");
    expect(texts(add, "hljs-keyword")).toEqual(["def"]);
    unmount();
    const b = render(
      <ToolUseCard part={{ kind: "tool", name: "Bash", input: { command: "x" }, id: "t", diff: "@@ a.py -1 +1 @@\n+def f():\n@@ b.txt -0,0 +1 @@\n+def f():" }} />,
    ).container.querySelectorAll('[data-diff="add"]');
    expect(b[0].querySelector(".hljs-keyword")).not.toBeNull();
    expect(b[1].querySelector(".hljs-keyword")).toBeNull();
  });
});

describe("Markdown", () => {
  it.each(["bash", "sh", "shell"])("colours commands in a %s fence", (lang) => {
    const { container } = render(<Markdown text={"```" + lang + "\ngit push --force\n```"} />);
    expect(texts(container, "hljs-title")).toEqual(["git"]);
    expect(texts(container, "hljs-option")).toEqual(["--force"]);
  });

  it("supports PowerShell fences", () => {
    const { container } = render(<Markdown text={"```powershell\nGet-Item x\n```"} />);
    expect(texts(container, "hljs-built_in")).toEqual(["Get-Item"]);
  });
});
