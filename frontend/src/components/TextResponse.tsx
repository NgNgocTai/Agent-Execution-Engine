import type { ComponentPropsWithoutRef } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import rehypeRaw from "rehype-raw";
import rehypeSanitize, { defaultSchema } from "rehype-sanitize";

const schema = {
  ...defaultSchema,
  // No images: text injected into a tool result could make the answer embed one, and
  // loading it would send data in its URL to another server without a click.
  tagNames: [
    ...(defaultSchema.tagNames || []).filter(tag => !["img", "picture", "source"].includes(tag)),
    "br", "details", "summary", "kbd", "mark", "u", "sub", "sup",
  ],
};

/** Styles live in the .markdown rules of index.css. */
const components = {
  table: ({ children }: ComponentPropsWithoutRef<"table">) => (
    <div className="markdown-table" tabIndex={0} role="region" aria-label="Bảng dữ liệu"><table>{children}</table></div>
  ),
  a: ({ href, children }: ComponentPropsWithoutRef<"a">) => (
    <a href={href} target="_blank" rel="noopener noreferrer nofollow">{children}</a>
  ),
};

interface Props {
  content: string;
  isStreaming: boolean;
}

export default function TextResponse({ content, isStreaming }: Props) {
  if (!content && !isStreaming) return null;

  return (
    <div className="text-[#1a1c1c] pt-1 font-sans">
      <div className="markdown">
        <ReactMarkdown remarkPlugins={[remarkGfm]} rehypePlugins={[rehypeRaw, [rehypeSanitize, schema]]} components={components}>
          {content}
        </ReactMarkdown>
      </div>
      {isStreaming && (
        <span className="inline-block w-[6px] h-4 bg-[#0050cb] ml-1 animate-pulse align-middle"></span>
      )}
    </div>
  );
}
