#!/usr/bin/env node
/**
 * extract.js — symbol map and standalone-block counting for JavaScript,
 * via Acorn (mcp_bifrost/languages/vendor/acorn.js — see PROVENANCE.md for
 * exactly what was vendored and why).
 *
 * THE RULE THAT OVERRIDES EVERYTHING, same as extract.php's header states
 * for PHP: this emits BYTE offsets and nothing else. Acorn reports
 * positions as indices into a JS string — UTF-16 code units, not bytes and
 * not Unicode codepoints — so every position is converted before it leaves
 * this process. A single astral character (an emoji, not a hypothetical)
 * before a symbol shifts every UTF-16 index after it by one relative to the
 * codepoint count, and shifts the byte offset further still. Consumers on
 * the Python side must never see a UTF-16 index; that is the whole point
 * of doing the conversion here, where the string and the buffer are both
 * still in hand.
 *
 * What this file does NOT do: validate syntax. `node --check` against a
 * real file on disk is the official answer for that (see javascript.py's
 * validate()) — officiality is absolute for validation and only a fidelity
 * proxy for extraction (brainstorm/java-javascript-final-plan.md §1.1), so
 * validation does not go through Acorn at all.
 *
 * Usage:
 *   node extract.js symbols <file> [--source-type=module|script]
 *   node extract.js count [--source-type=module|script]   (block on stdin)
 *
 * `symbols` emits a JSON document shaped like extract.php's:
 *   {file, bytes, source_type, n_symbols, symbols: [...], unaddressable: [...]}
 * `count` emits {count: N}.
 *
 * Exit codes:
 *   0  success
 *   2  usage error
 *   3  the file/block does not parse under either source type
 *   4  the self-check (see checkExtraction below) found an inconsistency —
 *      the offsets are not trustworthy and must not be used
 */

"use strict";

const fs = require("fs");
const path = require("path");
const acorn = require(path.join(__dirname, "vendor", "acorn.js"));

// ------------------------------------------------------------- byte offsets

/**
 * Build the two line tables this file's whole offset story rests on: the
 * UTF-16 index of the first unit of each line, and the byte offset of the
 * first byte of that same line. Built once per file, O(n) — the same shape
 * as PythonAdapter._line_starts, generalised to a second unit because
 * Acorn's positions are UTF-16 code units, not the byte offsets a Python
 * `str`'s `col_offset` measures against character boundaries.
 */
function buildLineTables(text, buf) {
  const u16Starts = [0];
  const byteStarts = [0];
  let u16 = 0;
  let bytePos = 0;
  for (const ch of text) {
    // Iterating a JS string with for-of yields whole codepoints (one or two
    // UTF-16 units each for astral characters), which is exactly the
    // granularity needed to keep the two tables in lockstep per line.
    const u16Len = ch.length; // 1 normally, 2 for an astral codepoint
    const byteLen = Buffer.byteLength(ch, "utf8");
    if (ch === "\n") {
      u16 += u16Len;
      bytePos += byteLen;
      u16Starts.push(u16);
      byteStarts.push(bytePos);
    } else {
      u16 += u16Len;
      bytePos += byteLen;
    }
  }
  return { u16Starts, byteStarts };
}

/**
 * Convert a single UTF-16 index into a byte offset, via a binary search for
 * the line it falls on and a `Buffer.byteLength` over the short remainder
 * of that line. O(log lines) to find the line, O(line length) for the
 * remainder — the per-line slice is short enough that the naive
 * `Buffer.byteLength(text.slice(0, i))` per symbol (O(n) per lookup,
 * quadratic overall) is not needed, and would not be fine on the bundled
 * artefacts this project's own hook exclusion predicate exists to keep out.
 */
function makeByteOf(text, tables) {
  const { u16Starts, byteStarts } = tables;
  return function byteOf(u16Index) {
    let lo = 0, hi = u16Starts.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (u16Starts[mid] <= u16Index) lo = mid; else hi = mid - 1;
    }
    const lineU16Start = u16Starts[lo];
    const lineByteStart = byteStarts[lo];
    return lineByteStart + Buffer.byteLength(
      text.slice(lineU16Start, u16Index), "utf8");
  };
}

// ------------------------------------------------------------- extraction

/**
 * What is a symbol. See brainstorm/java-javascript-final-plan.md §3.2 for
 * the reasoning behind each row. Only the forms listed there as
 * addressable are walked; everything else (object-literal methods,
 * `Foo.prototype.bar = ...`, nested function declarations, anonymous
 * functions) is left alone deliberately — count_symbols' own contract
 * ("a nested helper belongs to its parent") already covers the last case,
 * and the other two are phase-1 exclusions, not oversights.
 */
function functionKeyword(node) {
  // "async function* foo" / "function foo" — the node the caller already
  // has may be a FunctionDeclaration or FunctionExpression; only the
  // declaration case is walked here.
  return (node.async ? "async " : "") + "function" + (node.generator ? "*" : "");
}

function collectClassMembers(classNode, outerFqn, symbols) {
  for (const member of classNode.body.body) {
    if (member.type !== "MethodDefinition" && member.type !== "PropertyDefinition") {
      continue; // static blocks, etc. — not addressable, no name to hang one on
    }
    let name;
    if (member.computed) continue; // `[Symbol.iterator]() {}` — no static name
    if (member.key.type === "PrivateIdentifier") {
      name = "#" + member.key.name;
    } else if (member.key.type === "Identifier") {
      name = member.key.name;
    } else if (member.key.type === "Literal") {
      name = String(member.key.value);
    } else {
      continue;
    }

    if (member.type === "MethodDefinition") {
      if (member.value.type !== "FunctionExpression") continue; // shouldn't happen
      let fqnName = name;
      if (member.kind === "get") fqnName = "get " + name;
      else if (member.kind === "set") fqnName = "set " + name;
      else if (member.static) fqnName = "static " + name; // RF-8: disambiguates a static/instance name collision, the same way get/set already do
      symbols.push({
        name, fqn: `${outerFqn}.${fqnName}`, cls: outerFqn, kind: "function",
        start: member.start, end: member.end, abstract: false,
      });
    } else if (member.type === "PropertyDefinition" && member.value
               && (member.value.type === "ArrowFunctionExpression"
                   || member.value.type === "FunctionExpression")) {
      // A class field bound to a function — `bar = () => {}` — addressable
      // as a method of its class, same as PHP treats a closure property.
      let fqnName = member.static ? "static " + name : name;
      symbols.push({
        name, fqn: `${outerFqn}.${fqnName}`, cls: outerFqn, kind: "function",
        start: member.start, end: member.end, abstract: false,
      });
    }
    // A PropertyDefinition whose value is anything else (a string, a
    // number, an object literal) is a field, not a symbol — nothing to
    // hand the worker that looks like a unit of behaviour.
  }
}

/**
 * Walk one top-level statement. `outerStart`/`outerEnd` let an
 * export-wrapped declaration report the export keyword's own position as
 * the symbol's start — the export wrapper is part of the symbol, exactly
 * as a PHP docblock or a Python decorator is taken into the symbol it
 * introduces (see §3.2's export-wrapper finding: splicing between "export"
 * and the declaration it wraps silently un-exports or double-exports a
 * symbol, and only gate 1 catches the double-export direction, by luck).
 */
function walkTopLevel(node, symbols, unaddressable, outerStart, outerEnd) {
  const start = outerStart !== undefined ? outerStart : node.start;
  const end = outerEnd !== undefined ? outerEnd : node.end;

  if (node.type === "FunctionDeclaration" && node.id) {
    symbols.push({
      name: node.id.name, fqn: node.id.name, cls: null, kind: "function",
      start, end, abstract: false,
    });
  } else if (node.type === "ClassDeclaration" && node.id) {
    const name = node.id.name;
    symbols.push({
      name, fqn: name, cls: null, kind: "class",
      start, end, abstract: false,
    });
    collectClassMembers(node, name, symbols);
  } else if (node.type === "VariableDeclaration") {
    if (node.declarations.length !== 1) {
      // Multi-declarator statement: no single `const` to hand back as a
      // replacement, so this is refused rather than guessed at (§3.2).
      for (const d of node.declarations) {
        if (d.id && d.id.type === "Identifier") {
          unaddressable.push({
            name: d.id.name, reason: "multi-declarator statement",
            start_line: null, // filled in by the caller, which has line info
            start,
          });
        }
      }
      return;
    }
    const decl = node.declarations[0];
    if (decl.id && decl.id.type === "Identifier" && decl.init
        && (decl.init.type === "ArrowFunctionExpression"
            || decl.init.type === "FunctionExpression")) {
      symbols.push({
        name: decl.id.name, fqn: decl.id.name, cls: null, kind: "function",
        start, end, abstract: false,
      });
    }
    // Anything else bound by a single `const`/`let`/`var` (a number, an
    // object literal, a call result) is not a unit of behaviour — no
    // symbol, same as a PHP property assignment outside a method.
  } else if (node.type === "ExportNamedDeclaration" && node.declaration) {
    walkTopLevel(node.declaration, symbols, unaddressable, node.start, node.end);
  } else if (node.type === "ExportDefaultDeclaration"
             && (node.declaration.type === "FunctionDeclaration"
                 || node.declaration.type === "ClassDeclaration")) {
    walkTopLevel(node.declaration, symbols, unaddressable, node.start, node.end);
  }
  // FunctionDeclaration/ClassDeclaration with no `id` (an anonymous
  // `export default function() {}`) has no name to address by — skipped,
  // same as PHP's anonymous classes.
}

function lineOf(lineStarts, u16Index) {
  let lo = 0, hi = lineStarts.length - 1;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (lineStarts[mid] <= u16Index) lo = mid; else hi = mid - 1;
  }
  return lo + 1; // 1-based
}

/**
 * The extraction gate that does not exist anywhere else (§3.4). Neither
 * check here can catch a WRONG boundary — that is `check_extraction`'s job
 * on the Python side, parsing the extracted slice in isolation and
 * requiring it to declare exactly one symbol (gates.py). What this DOES
 * catch is the conversion itself being wrong: an off-by-one in `byteOf`,
 * or a file whose declared encoding does not round-trip through UTF-8 at
 * all. Being honest about which failure class each check covers is the
 * point RF-5 raised against overstating this self-check's reach.
 */
function checkExtraction(text, buf, symbols) {
  if (Buffer.byteLength(text, "utf8") !== buf.length) {
    return "the file does not round-trip through UTF-8 — refusing to trust any offset derived from it";
  }
  const sorted = [...symbols].sort((a, b) => a.start_byte - b.start_byte);
  for (const s of sorted) {
    const expected = buf.slice(s.start_byte, s.end_byte).toString("utf8");
    const actual = text.slice(s.start_u16, s.end_u16);
    if (expected !== actual) {
      return `${s.fqn}: byte slice and UTF-16 slice disagree — the ` +
             `conversion is wrong for this symbol`;
    }
  }
  // Sorted, and no overlap except by containment (a container legitimately
  // encloses its own members).
  for (let i = 0; i < sorted.length; i++) {
    for (let j = i + 1; j < sorted.length; j++) {
      const a = sorted[i], b = sorted[j];
      if (b.start_byte >= a.end_byte) break; // sorted — nothing further overlaps a
      const aContainsB = a.start_byte <= b.start_byte && b.end_byte <= a.end_byte;
      const bContainsA = b.start_byte <= a.start_byte && a.end_byte <= b.end_byte;
      if (!aContainsB && !bContainsA) {
        return `${a.fqn} and ${b.fqn} overlap without either containing the other`;
      }
    }
  }
  return null;
}

function extractSymbols(filePath, preferredSourceType) {
  const buf = fs.readFileSync(filePath);
  const attempts = preferredSourceType === "script"
    ? ["script", "module"] : ["module", "script"];

  let text = null, tree = null, sourceType = null, parseError = null;
  for (const attempt of attempts) {
    try {
      const t = buf.toString("utf8");
      tree = acorn.parse(t, {
        ecmaVersion: "latest", sourceType: attempt, allowHashBang: true,
      });
      text = t;
      sourceType = attempt;
      break;
    } catch (e) {
      parseError = e;
    }
  }
  if (tree === null) {
    process.stderr.write(`${filePath}: does not parse as module or script: ` +
      `${parseError && parseError.message}\n`);
    process.exit(3);
  }

  const tables = buildLineTables(text, buf);
  const byteOf = makeByteOf(text, tables);

  const rawSymbols = [];
  const unaddressable = [];
  for (const node of tree.body) {
    walkTopLevel(node, rawSymbols, unaddressable);
  }

  const symbols = rawSymbols.map((s) => {
    const start_byte = byteOf(s.start);
    const end_byte = byteOf(s.end);
    const start_line = lineOf(tables.u16Starts, s.start);
    const end_line = lineOf(tables.u16Starts, s.end);
    return {
      name: s.name, fqn: s.fqn, class: s.cls, kind: s.kind,
      start_byte, end_byte, start_u16: s.start, end_u16: s.end,
      start_line, end_line,
      n_lines: end_line - start_line + 1,
      abstract: s.abstract, doc_start_byte: null,
    };
  });

  const selfCheckError = checkExtraction(text, buf, symbols);
  if (selfCheckError) {
    process.stderr.write(`${filePath}: extraction self-check failed: ${selfCheckError}\n`);
    process.exit(4);
  }

  // Strip the working fields the self-check needed but callers should not
  // see — start_u16/end_u16 are this file's own business, never crossed
  // into Python (the rule stated at the top of this file).
  for (const s of symbols) {
    delete s.start_u16;
    delete s.end_u16;
  }

  const out = {
    file: filePath,
    bytes: buf.length,
    source_type: sourceType,
    n_symbols: symbols.length,
    symbols,
    unaddressable: unaddressable.map((u) => ({
      name: u.name, reason: u.reason,
      start_line: lineOf(tables.u16Starts, u.start),
    })),
  };
  process.stdout.write(JSON.stringify(out) + "\n");
}

// ------------------------------------------------------------- count

/**
 * How many symbols a standalone block declares at its own level — the same
 * contract as every other adapter's count_symbols. A block that is a class
 * member on its own (`bar() {}`) is not a valid program, so the probe-class
 * wrapper PhpAdapter already uses is mirrored here for the same reason.
 */
function countSymbols(block) {
  const attempts = ["module", "script"];

  // Attempt 1: the block parses bare — a top-level function, class, or
  // const-bound arrow, possibly still carrying its `export` wrapper.
  for (const sourceType of attempts) {
    try {
      const tree = acorn.parse(block, { ecmaVersion: "latest", sourceType });
      let count = 0;
      for (const node of tree.body) {
        let inner = node;
        if ((node.type === "ExportNamedDeclaration"
             || node.type === "ExportDefaultDeclaration") && node.declaration) {
          inner = node.declaration;
        }
        if (inner.type === "FunctionDeclaration" || inner.type === "ClassDeclaration") {
          count++;
        } else if (inner.type === "VariableDeclaration" && inner.declarations.length === 1) {
          const d = inner.declarations[0];
          if (d.init && (d.init.type === "ArrowFunctionExpression"
                         || d.init.type === "FunctionExpression")) {
            count++;
          }
        }
      }
      return count;
    } catch (e) { /* try the next source type, then the probe */ }
  }

  // Attempt 2: not a valid program on its own — a bare class member
  // (`bar() {}`, `static bar() {}`, `get x() {}`, a class field arrow).
  // Wrap it the way PhpAdapter wraps a bare method in a probe class.
  const probeName = "__BifrostProbe";
  try {
    const wrapped = `class ${probeName} { ${block} }`;
    const tree = acorn.parse(wrapped, { ecmaVersion: "latest", sourceType: "script" });
    const classNode = tree.body[0];
    return classNode.body.body.filter(
      (m) => m.type === "MethodDefinition" || m.type === "PropertyDefinition"
    ).length;
  } catch (e) {
    throw new Error(`block is not parsable on its own: ${e.message}`);
  }
}

// ------------------------------------------------------------- main

function main() {
  const args = process.argv.slice(2);
  const cmd = args[0];
  const sourceTypeArg = args.find((a) => a.startsWith("--source-type="));
  const preferredSourceType = sourceTypeArg ? sourceTypeArg.split("=")[1] : undefined;

  if (cmd === "symbols") {
    const filePath = args[1];
    if (!filePath) {
      process.stderr.write("usage: node extract.js symbols <file> [--source-type=module|script]\n");
      process.exit(2);
    }
    extractSymbols(filePath, preferredSourceType);
    return;
  }

  if (cmd === "count") {
    let block = "";
    try {
      block = fs.readFileSync(0, "utf8"); // stdin
    } catch (e) {
      process.stderr.write(`count: could not read stdin: ${e.message}\n`);
      process.exit(2);
    }
    try {
      const count = countSymbols(block);
      process.stdout.write(JSON.stringify({ count }) + "\n");
    } catch (e) {
      process.stderr.write(`${e.message}\n`);
      process.exit(5);
    }
    return;
  }

  process.stderr.write("usage: node extract.js symbols <file> [--source-type=...]\n" +
                        "       node extract.js count [--source-type=...]   (block on stdin)\n");
  process.exit(2);
}

main();
