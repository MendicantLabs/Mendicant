import ReactMarkdown from 'react-markdown'
import rehypeSanitize, { defaultSchema } from 'rehype-sanitize'
import remarkGfm from 'remark-gfm'
import { safeUrlTransform } from '@/lib/format'

export function SafeMarkdown({ text }: { text: string }) {
  return (
    <div className="markdown-body break-words text-sm leading-relaxed text-foreground">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        rehypePlugins={[[rehypeSanitize, defaultSchema]]}
        urlTransform={safeUrlTransform}
        components={{
          a: ({ href, children }) => (
            <a href={href || '#'} target="_blank" rel="noopener noreferrer" className="text-blue-700 underline dark:text-blue-300">
              {children}
            </a>
          ),
          pre: ({ children }) => <pre className="my-2 overflow-x-auto rounded-md bg-muted p-3 font-mono text-xs">{children}</pre>,
          code: ({ children, className }) => (
            <code className={className ? `font-mono text-xs ${className}` : 'rounded bg-muted px-1 py-0.5 font-mono text-xs'}>{children}</code>
          ),
          ul: ({ children }) => <ul className="my-2 list-disc space-y-1 pl-5">{children}</ul>,
          ol: ({ children }) => <ol className="my-2 list-decimal space-y-1 pl-5">{children}</ol>,
          p: ({ children }) => <p className="my-2 first:mt-0 last:mb-0">{children}</p>,
          table: ({ children }) => (
            <div className="my-2 overflow-x-auto">
              <table className="w-full border-collapse text-xs">{children}</table>
            </div>
          ),
          th: ({ children }) => <th className="border border-border bg-muted p-1.5 text-left">{children}</th>,
          td: ({ children }) => <td className="border border-border p-1.5">{children}</td>,
        }}
      >
        {text || ''}
      </ReactMarkdown>
    </div>
  )
}
