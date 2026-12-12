import { memo, useCallback, useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import rehypeHighlight from "rehype-highlight";
import { Check, Copy } from "lucide-react";
import { copyText } from "../lib/clipboard";
import { Diagram } from "./Diagram";

/** Pull the fence's language and raw text back out of the element
 *  react-markdown handed us. The AST is gone by this point; the className
 *  react-markdown puts on <code> is the only record of what the fence said. */
function readFence(children: React.ReactNode): { lang: string; text: string } {
  const el = Array.isArray(children) ? children[0] : children;
  const props = (el as { props?: Record<string, unknown> })?.props ?? {};
  const className = typeof props.className === "string" ? props.className : "";
  const match = /language-([\w-]+)/.exec(className);
  const raw = props.children;
  const text = typeof raw === "string" ? raw : Array.isArray(raw) ? raw.join("") : "";
  return { lang: match ? match[1].toLowerCase() : "", text };
}

function CodeBlock({ children }: { children?: React.ReactNode }) {
  const [copied, setCopied] = useState(false);
  const onCopy = useCallback(
    async (e: React.MouseEvent<HTMLButtonElement>) => {
      const pre = e.currentTarget.parentElement?.querySelector("pre");
      if (!pre) return;
      if (await copyText(pre.innerText)) {
        setCopied(true);
        setTimeout(() => setCopied(false), 1600);
      }
    },
    [],
  );

  // A mermaid fence is a picture, not a listing. Diagrams are the one thing a
  // chat about system design asks for constantly, and a wall of `graph TD`
  // is strictly worse than the drawing it describes.
  const { lang, text } = readFence(children);
  if (lang === "mermaid" && text.trim()) return <Diagram code={text} />;

  return (
    <div className="group relative">
      <pre>{children}</pre>
      <button
        type="button"
        onClick={onCopy}
        aria-label={copied ? "Copied" : "Copy code"}
        className="touch-visible absolute right-2 top-2 rounded-sm p-1.5 text-slate-soft opacity-0
                   transition group-hover:opacity-100 focus-visible:opacity-100
                   hover:bg-slate-rule hover:text-slate-ink"
      >
        {copied ? <Check size={14} /> : <Copy size={14} />}
      </button>
    </div>
  );
}

const COMPONENTS = {
  pre: CodeBlock,
} as const;

/* On bundle size: rehype-highlight does `settings.languages || common`, and
   `common` is a static import it always references, so naming a subset cannot
   tree-shake the other ~35 grammars -- it only ADDS to them. An earlier pass
   here "trimmed" the language list and grew the bundle by 28 kB. Left at the
   default deliberately; the real lever would be lazy-loading this module, not
   configuring it. */

/**
 * Memoised on content. A full markdown re-parse costs about 1.3 ms, which is
 * affordable once but not sixty times a second across a long conversation --
 * and completed messages never change, so re-rendering them while a later
 * message streams is pure waste.
 */
export const Answer = memo(function Answer({ content }: { content: string }) {
  return (
    <div className="prose-answer">
      <Markdown
        remarkPlugins={[remarkGfm]}
        rehypePlugins={[rehypeHighlight]}
        components={COMPONENTS}
      >
        {content}
      </Markdown>
    </div>
  );
});
