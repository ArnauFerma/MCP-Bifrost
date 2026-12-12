# Vendored dependencies

## acorn.js

- **Package:** `acorn` — a small, dependency-free, spec-compliant ECMAScript
  parser; the parser underneath ESLint, Webpack, Rollup, and Babel's parser
  lineage. See `brainstorm/java-javascript-final-plan.md` §1.2 for why this
  specific package was chosen over the alternatives considered (Espree wraps
  Acorn; Meriyah and swc are less widely exercised or drag a native binary;
  the TypeScript compiler API is a much larger dependency and is not
  official for JavaScript either).
- **Version:** 8.16.0
- **License:** MIT (`ACORN-LICENSE` in this directory, copied verbatim from
  the upstream package's own `LICENSE` file)
- **Source:** `https://registry.npmjs.org/acorn/-/acorn-8.16.0.tgz`
- **File vendored:** `dist/acorn.js` from that tarball — the package's own
  `main` entry point (a UMD build, `require()`-able from plain Node with no
  bundler), unmodified.
- **Downloaded:** 2026-08-30
- **Integrity, both checked before this file was committed:**
  - npm registry's own published `shasum` (SHA-1) for the tarball:
    `4ce79c89be40afe7afe8f3adb902a1f1ce9ac08a` — verified against the
    downloaded `.tgz` before extraction.
  - SHA-256 of the extracted `dist/acorn.js` itself, the file actually
    vendored here: `2261c5f0e4abe860e889dfc67081683a4ba4d27deb7f4cbc8ad06a1b7fdd510c`
    — this is the value `tests/test_vendor.py` pins and re-checks on every
    test run.

## Why vendored rather than an `npm` dependency

Decided in `brainstorm/java-javascript-final-plan.md` §1.3: a single pinned
file, committed and hash-checked, rather than a `package.json` dependency
resolved at install time. This keeps `pyproject.toml`'s `dependencies = []`
literally true, needs no `npm install` step, has no version drift between
machines, and confines the supply-chain surface to the one commit that
introduces or updates this file — a `git diff` on this path is the whole
audit trail, rather than a lockfile plus whatever `npm` resolved that day.

## Updating this file

1. Fetch the new version's metadata: `curl -sS https://registry.npmjs.org/acorn/<version>`
   and read `dist.tarball` and `dist.shasum` from the response.
2. Download the tarball and verify it against that `shasum` (SHA-1) before
   extracting anything.
3. Extract `dist/acorn.js` from the tarball's `package/` directory, copy it
   here unmodified, and copy `package/LICENSE` over `ACORN-LICENSE` if it
   changed.
4. Compute the new file's SHA-256 and update both the entry above and the
   pinned hash in `tests/test_vendor.py`.
5. Record the version bump, the reason, and both hashes in `CHANGELOG.md`.
