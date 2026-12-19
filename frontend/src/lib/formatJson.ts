/** Format valid JSON without altering the spelling or order of its tokens. */
export function formatJson(text: string): string {
  const tokens = text.match(/"(?:[^"\\]|\\.)*"|[{}[\],:]|[^"{}[\],:\s]+/gu) ?? [];
  let depth = 0;
  const line = () => "\n" + "  ".repeat(depth);

  return tokens.map((token, index) => {
    switch (token) {
      case "{":
      case "[":
        if (tokens[index + 1] === (token === "{" ? "}" : "]")) return token;
        depth++;
        return token + line();
      case "}":
      case "]":
        if (tokens[index - 1] === (token === "}" ? "{" : "[")) return token;
        depth--;
        return line() + token;
      case ",":
        return token + line();
      case ":":
        return ": ";
      default:
        return token;
    }
  }).join("");
}
