// Ground truth for JS/TS failure points, from the TypeScript compiler's real AST.
// Independent of yakov.LLM: it never reads the index or the scanner, only the source files.
//
//   node eval/v32/js_truth.js /path/to/checkouts > eval/v32/js_truth.json
//
// Per file (app code: not tests, not node_modules/dist/build, not minified):
//   throw      - line, enclosing function, message literal of `new X("...")` / a string, if any
//   catch      - try/catch clause: line, swallow (empty or only logs), rethrow
//   promise_catch - `.catch(handler)`: line, swallow (handler empty / only logs / returns nothing useful)
//   reject     - Promise.reject(...) or reject(...) inside new Promise
//   await      - await expression: line, inside a try block or not
//   error_response - server sends 4xx/5xx: res.status(N), reply.code(N), {status: N} in Response/json
//   http_check - client checks an HTTP result: `.ok`, `.status ===/>=` on a response
//   db         - database call: prisma.x.op, db/pool/client.query|execute, supabase.from().insert..., .save(), idb put/add
//   env        - process.env.X / process.env["X"] / import.meta.env.X / destructured from process.env; default value?
//   route      - express/fastify/router route registration, Next.js route handler export
const ts = require(require('child_process').execSync('npm root -g').toString().trim() + '/typescript');
const fs = require('fs');
const path = require('path');

const SKIP = /(^|\/)(node_modules|dist|build|out|coverage|\.next|vendor|\.git)(\/|$)/;
const TEST = /(^|\/)(tests?|__tests__|e2e|spec)\/|\.(test|spec)\.[jt]sx?$/;
const EXT = /\.(js|jsx|ts|tsx|mjs|cjs)$/;

function files(root) {
  const out = [];
  (function walk(d) {
    for (const e of fs.readdirSync(d, { withFileTypes: true })) {
      const p = path.join(d, e.name);
      const rel = path.relative(root, p).split(path.sep).join('/');
      if (e.isDirectory()) { if (!SKIP.test(rel + '/')) walk(p); }
      else if (EXT.test(e.name) && !SKIP.test(rel) && !TEST.test(rel) && !/\.min\.js$/.test(e.name)) out.push(rel);
    }
  })(root);
  return out;
}

const LOG_ONLY = (block) => block.statements.every((s) => ts.isExpressionStatement(s) && ts.isCallExpression(s.expression)
  && /^console\.|^(log|logger|warn|debug)\b|\.(log|warn|error|debug|info)$/.test(s.expression.expression.getText()));

function analyse(rel, text) {
  const kind = /\.tsx$/.test(rel) ? ts.ScriptKind.TSX : /\.ts$/.test(rel) ? ts.ScriptKind.TS : /\.jsx$/.test(rel) ? ts.ScriptKind.JSX : ts.ScriptKind.JS;
  const sf = ts.createSourceFile(rel, text, ts.ScriptTarget.Latest, true, kind);
  const line = (n) => sf.getLineAndCharacterOfPosition(n.getStart(sf)).line + 1;
  const pts = [];
  const add = (k, n, extra) => pts.push({ kind: k, line: line(n), ...extra });
  const fname = (n) => {
    for (let p = n.parent; p; p = p.parent) {
      if ((ts.isFunctionDeclaration(p) || ts.isMethodDeclaration(p)) && p.name) return p.name.getText(sf);
      if ((ts.isArrowFunction(p) || ts.isFunctionExpression(p)) && p.parent && ts.isVariableDeclaration(p.parent)) return p.parent.name.getText(sf);
    }
    return '(module)';
  };
  const inTry = (n) => { for (let p = n.parent; p; p = p.parent) { if (ts.isTryStatement(p) && n.pos >= p.tryBlock.pos && n.end <= p.tryBlock.end) return true; if (ts.isFunctionLike(p)) return false; } return false; };
  const literal = (e) => (e && (ts.isStringLiteral(e) || ts.isNoSubstitutionTemplateLiteral(e))) ? e.text : e && ts.isTemplateExpression(e) ? e.head.text : '';
  function visit(n) {
    if (ts.isThrowStatement(n)) {
      let msg = '';
      const e = n.expression;
      if (e && ts.isNewExpression(e) && e.arguments && e.arguments.length) msg = literal(e.arguments[0]);
      else msg = literal(e);
      add('throw', n, { func: fname(n), msg: msg.slice(0, 160) });
    } else if (ts.isCatchClause(n)) {
      const b = n.block;
      const rethrow = b.statements.some((s) => ts.isThrowStatement(s));
      add('catch', n, { swallow: !rethrow && (b.statements.length === 0 || LOG_ONLY(b)), rethrow });
    } else if (ts.isCallExpression(n)) {
      const callee = n.expression.getText(sf);
      if (ts.isPropertyAccessExpression(n.expression) && n.expression.name.text === 'catch' && n.arguments.length) {
        const h = n.arguments[0];
        let swallow = false;
        if ((ts.isArrowFunction(h) || ts.isFunctionExpression(h))) {
          if (ts.isBlock(h.body)) swallow = h.body.statements.length === 0 || LOG_ONLY(h.body);
          else swallow = /^(null|undefined|\[\]|\{\}|false|''|""|void 0)$/.test(h.body.getText(sf)) || /^console\./.test(h.body.getText(sf));
        }
        add('promise_catch', n.expression.name, { swallow });   // the line of `.catch`, not of the start of the chain
      }
      if (/^Promise\.reject$/.test(callee) || (callee === 'reject' && n.arguments.length)) add('reject', n, {});
      const st = /(?:^|\.)(?:res|reply|response|ctx|c)\.(?:status|code)$/.test(callee) && n.arguments[0] && ts.isNumericLiteral(n.arguments[0]) ? +n.arguments[0].text : 0;
      if (st >= 400) add('error_response', n, { code: st });
      if (/(?:^|\.)prisma\.\w+\.(?:create|createMany|update|updateMany|upsert|delete|deleteMany|find\w*|count|aggregate)$/.test(callee)
        || /(?:^|\.)(?:db|pool|client|conn|connection|knex|sql|tx|trx)\.(?:query|execute|insert|update|delete|run|exec|transaction)$/.test(callee)
        || /\.from\([^)]*\)\.(?:insert|update|upsert|delete|select)$/.test(callee)
        || /(?:^|\.)(?:store|objectStore\([^)]*\)|tx\.objectStore\([^)]*\))\.(?:put|add|delete|clear)$/.test(callee)
        || /(?:^|\.)(?:db|idb)\.(?:put|add|get|getAll|delete|transaction)$/.test(callee)) add('db', n, { call: callee.slice(0, 80) });
    } else if (ts.isPropertyAccessExpression(n) || ts.isElementAccessExpression(n)) {
      const obj = n.expression.getText(sf);
      if (obj === 'process.env' || obj === 'import.meta.env') {
        const name = ts.isPropertyAccessExpression(n) ? n.name.text : literal(n.argumentExpression);
        if (/^[A-Z][A-Z0-9_]*$/.test(name)) {
          const par = n.parent;
          const dflt = par && ts.isBinaryExpression(par) && par.left === n && [ts.SyntaxKind.QuestionQuestionToken, ts.SyntaxKind.BarBarToken].includes(par.operatorToken.kind);
          add('env', n, { name, default: !!dflt, build_time: obj === 'import.meta.env' || /^(VITE_|NEXT_PUBLIC_|REACT_APP_)/.test(name) });
        }
      }
      if (ts.isPropertyAccessExpression(n) && (n.name.text === 'ok' || n.name.text === 'status') && n.parent
        && (ts.isPrefixUnaryExpression(n.parent) || (ts.isBinaryExpression(n.parent) && /^[=!<>]=?=?$/.test(n.parent.operatorToken.getText(sf))))
        && /res|response|r$|resp/i.test(n.expression.getText(sf))) add('http_check', n, {});
    } else if (ts.isAwaitExpression(n)) {
      add('await', n, { in_try: inTry(n) });
    } else if (ts.isVariableDeclaration(n) && ts.isObjectBindingPattern(n.name) && n.initializer && /^(process\.env|import\.meta\.env)$/.test(n.initializer.getText(sf))) {
      for (const el of n.name.elements) add('env', el, { name: (el.propertyName || el.name).getText(sf), default: !!el.initializer, build_time: n.initializer.getText(sf) === 'import.meta.env' });
    } else if (ts.isPropertyAssignment(n) && n.name.getText(sf) === 'status' && ts.isNumericLiteral(n.initializer) && +n.initializer.text >= 400) {
      add('error_response', n, { code: +n.initializer.text });
    }
    if (ts.isCallExpression(n) && ts.isPropertyAccessExpression(n.expression) && /^(get|post|put|patch|delete|all|use)$/.test(n.expression.name.text)
      && /^(app|router|api|server|fastify|r)$/.test(n.expression.expression.getText(sf)) && n.arguments[0] && ts.isStringLiteral(n.arguments[0]) && n.arguments[0].text.startsWith('/')) {
      add('route', n, { method: n.expression.name.text.toUpperCase(), path: n.arguments[0].text });
    }
    if (ts.isFunctionDeclaration(n) && n.name && /^(GET|POST|PUT|PATCH|DELETE)$/.test(n.name.text) && /(^|\/)route\.[jt]s$/.test(rel)
      && (n.modifiers || []).some((m) => m.kind === ts.SyntaxKind.ExportKeyword)) add('route', n, { method: n.name.text, path: '(next route)' });
    ts.forEachChild(n, visit);
  }
  visit(sf);
  return pts;
}

const root = process.argv[2];
const out = {};
for (const repo of fs.readdirSync(root)) {
  const dir = path.join(root, repo);
  if (!fs.statSync(dir).isDirectory()) continue;
  for (const rel of files(dir)) {
    const text = fs.readFileSync(path.join(dir, rel), 'utf8');
    if (text.length > 400000) continue;
    const pts = analyse(rel, text);
    out[`${repo.toLowerCase()}:${rel}`] = pts;
  }
}
process.stdout.write(JSON.stringify(out));
