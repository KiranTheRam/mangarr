import DOMPurify from "dompurify";

/** AniList sends HTML; MangaUpdates sends Markdown, of which descriptions only
 * use bold text, headings and blank lines. */
export function descriptionHtml(text: string): string {
  const html = text
    .trim()
    .replace(/^#{1,6}[ \t]+/gm, "")
    .replace(/\*\*(?=\S)([^*\n]+?)\*\*/g, "<b>$1</b>");
  if (/<(br|p)\b/i.test(html)) return html;
  return html.replace(/[ \t]*\n[ \t]*/g, "\n").replace(/\n{2,}/g, "<br><br>").replace(/\n/g, "<br>");
}

/** Series descriptions come from third-party metadata providers (AniList,
 * MangaUpdates) — community-editable content that must never run script in a
 * UI that holds the API key. Allow only basic formatting. */
export function sanitizeDescription(html: string): string {
  return DOMPurify.sanitize(descriptionHtml(html), {
    ALLOWED_TAGS: [
      "a", "b", "strong", "i", "em", "u", "s", "br", "p", "span",
      "ul", "ol", "li", "blockquote",
    ],
    ALLOWED_ATTR: ["href"],
  });
}
