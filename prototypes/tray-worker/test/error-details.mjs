import assert from "node:assert/strict";
import { readdirSync } from "node:fs";
import { fileURLToPath } from "node:url";

export function checkErrorDetails(ts, directory) {
  const paths = readdirSync(directory).filter(name => name.endsWith(".ts") && !name.endsWith(".d.ts"))
    .map(name => fileURLToPath(new URL(name, directory)));
  const program = ts.createProgram(paths, { target: ts.ScriptTarget.ESNext, module: ts.ModuleKind.NodeNext });
  const checker = program.getTypeChecker();
  const limitCodes = new Set([
    "authorization_required", "invalid_chunks", "invalid_files", "invalid_limit", "request_limit",
    "stale_signature", "tier_required", "upload_expired", "weak_passphrase",
  ]);

  function template(node) {
    if (ts.isIdentifier(node)) {
      let symbol = checker.getSymbolAtLocation(node);
      if (symbol?.flags & ts.SymbolFlags.Alias) symbol = checker.getAliasedSymbol(symbol);
      const initializer = symbol?.valueDeclaration?.initializer;
      return initializer && template(initializer);
    }
    if (ts.isStringLiteralLike(node)) return { text: node.text, hasNumber: /\d/.test(node.text) };
    if (ts.isTemplateExpression(node)) {
      const text = node.head.text + node.templateSpans.map(span => span.literal.text).join("");
      const hasNumber = /\d/.test(text) || node.templateSpans.some(({ expression }) => {
        const value = ts.isCallExpression(expression) && ts.isPropertyAccessExpression(expression.expression)
          ? expression.expression.expression : expression;
        return Boolean(checker.getTypeAtLocation(value).flags & ts.TypeFlags.NumberLike);
      });
      return { text, hasNumber };
    }
  }

  let checked = 0;
  for (const path of paths) {
    const source = program.getSourceFile(path);
    function visit(node) {
      if ((ts.isCallExpression(node) && ["fail", "problem"].includes(node.expression.getText(source))) ||
          (ts.isNewExpression(node) && node.expression.getText(source) === "HttpError")) {
        const [status, code, detail] = node.arguments;
        // Dynamic forwarding and the database error table are covered by response tests.
        if (ts.isStringLiteral(code)) {
          const message = detail && template(detail);
          const line = source.getLineAndCharacterOfPosition(node.getStart(source)).line + 1;
          assert.ok(message?.text.trim(), `Missing detail for ${code.text} at ${path}:${line}`);
          if (["413", "429", "507"].includes(status.getText(source)) || limitCodes.has(code.text))
            assert.ok(message.hasNumber, `Missing numeric limit for ${code.text} at ${path}:${line}`);
          checked++;
        }
      }
      ts.forEachChild(node, visit);
    }
    visit(source);
  }
  assert.ok(checked > 0);
}
