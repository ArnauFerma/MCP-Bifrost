import com.sun.source.tree.*;
import com.sun.source.util.*;
import javax.tools.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.net.URI;
import java.nio.file.*;
import java.util.*;

/**
 * Extract.java — symbol map and standalone-block counting for Java, via
 * javax.tools + com.sun.source.* (the JDK's own Compiler Tree API).
 *
 * `.parse()` only, never `.analyze()` — the same boundary gate 1 draws in
 * every other language. Resolving imports and types needs a classpath a
 * single file lifted out of a real project almost never has; the parse
 * phase gives a syntax tree and nothing more, which is exactly what a
 * syntax-only gate needs. Verified empirically (Phase JV-1, probe 5):
 * `parse()` on a file whose imports do not resolve produces zero
 * diagnostics and a fully walkable tree.
 *
 * THE RULE THAT OVERRIDES EVERYTHING, same as extract.php and extract.js:
 * this emits BYTE offsets and nothing else. `SourcePositions` reports
 * positions in a `CharSequence` — Java `char`, itself a UTF-16 code unit,
 * so a supplementary character occupies two positions here exactly as it
 * does in JavaScript. The conversion happens here, once, before anything
 * crosses into Python.
 *
 * Usage:
 *   java -cp <dir> Extract symbols <file>
 *   java -cp <dir> Extract count            (block on stdin)
 *
 * Exit codes: 0 success, 2 usage error, 3 does not parse, 4 self-check
 * failure (the offsets are not trustworthy).
 */
public class Extract {

    public static void main(String[] args) throws Exception {
        if (args.length < 1) { usage(); System.exit(2); }
        if (args[0].equals("symbols")) {
            if (args.length < 2) { usage(); System.exit(2); }
            extractSymbols(args[1]);
        } else if (args[0].equals("count")) {
            countSymbols();
        } else {
            usage();
            System.exit(2);
        }
    }

    static void usage() {
        System.err.println("usage: java Extract symbols <file>");
        System.err.println("       java Extract count            (block on stdin)");
    }

    // ------------------------------------------------------------ symbols

    /** One addressable symbol, in character positions until the very end,
     * where everything is converted to bytes in one pass. */
    static class Sym {
        String name, fqn, cls, kind;
        long startChar, endChar;
        boolean isAbstract;
        long docStartByte = -1; // -1 means "none", filled in after byte conversion
        String plainName;       // name before overload disambiguation, used to group
        List<String> paramTypes = new ArrayList<>();
    }

    static void extractSymbols(String filePath) throws Exception {
        byte[] buf = Files.readAllBytes(Paths.get(filePath));
        String text = new String(buf, StandardCharsets.UTF_8);

        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        if (compiler == null) {
            System.err.println(filePath + ": no system Java compiler — a JDK is required, a JRE is not enough");
            System.exit(3);
            return;
        }
        StandardJavaFileManager fm = compiler.getStandardFileManager(null, null, StandardCharsets.UTF_8);
        Iterable<? extends JavaFileObject> files =
            fm.getJavaFileObjectsFromStrings(Collections.singletonList(filePath));
        DiagnosticCollector<JavaFileObject> diagnostics = new DiagnosticCollector<>();

        CompilationUnitTree cu;
        JavacTask task;
        try {
            task = (JavacTask) compiler.getTask(null, fm, diagnostics, null, null, files);
            cu = task.parse().iterator().next();
        } catch (Exception e) {
            System.err.println(filePath + ": does not parse: " + e.getMessage());
            System.exit(3);
            return;
        }

        // Report only the first error, not every diagnostic joined — the
        // same surgery PhpAdapter.validate performs on `php -l`'s output,
        // for the same reason: a wall of diagnostics is not what a worker
        // or an orchestrator can act on, and Diagnostic's own toString()
        // already carries the path and line, so nothing is prefixed again.
        Diagnostic<? extends JavaFileObject> firstError = null;
        for (Diagnostic<? extends JavaFileObject> d : diagnostics.getDiagnostics()) {
            if (d.getKind() == Diagnostic.Kind.ERROR) {
                firstError = d;
                break;
            }
        }
        if (firstError != null) {
            System.err.println(firstError.toString());
            System.exit(3);
            return;
        }

        Trees trees = Trees.instance(task);
        SourcePositions positions = trees.getSourcePositions();

        List<Sym> symbols = new ArrayList<>();
        for (Tree typeDecl : cu.getTypeDecls()) {
            if (typeDecl instanceof ClassTree) {
                walkContainer((ClassTree) typeDecl, null, cu, positions, symbols, text);
            }
        }

        disambiguateOverloads(symbols);

        LineTables tables = buildLineTables(text, buf);
        for (Sym s : symbols) {
            long startByte = charToByte(text, tables, s.startChar);
            s.docStartByte = findDocStart(buf, startByte);
        }

        String selfCheckError = checkExtraction(text, buf, tables, symbols);
        if (selfCheckError != null) {
            System.err.println(filePath + ": extraction self-check failed: " + selfCheckError);
            System.exit(4);
            return;
        }

        System.out.println(renderSymbolsJson(filePath, buf.length, symbols, text, tables));
    }

    /**
     * A container (class/interface/enum/record/@interface) is a symbol in
     * its own right — the same design PHP and JavaScript both use — and
     * its methods and nested types are walked underneath it. Nesting uses
     * "." as the separator, Java's own syntax for it (`Outer.Inner`), where
     * PHP uses "::" for the analogous relationship.
     *
     * Fields, static/instance initialiser blocks, anonymous classes,
     * lambdas and local classes are never reached here: fields and
     * initialisers are members with no addressable shape (no name to hang
     * one on, in the initialiser case), and the other three live inside
     * method bodies, which this walk never descends into — the same
     * boundary every other adapter draws around "a nested helper belongs
     * to its parent."
     */
    static void walkContainer(ClassTree cls, String outerFqn, CompilationUnitTree cu,
                              SourcePositions positions, List<Sym> symbols, String text) {
        String name = cls.getSimpleName().toString();
        if (name.isEmpty()) return; // anonymous class — should not reach here, but never addressable if it did

        String fqn = outerFqn == null ? name : outerFqn + "." + name;
        long start = positions.getStartPosition(cu, cls);
        long end = positions.getEndPosition(cu, cls);
        if (start < 0 || end < 0) return; // NOPOS — should not happen post-JV-1, but never trust silently

        Sym container = new Sym();
        container.name = name;
        container.fqn = fqn;
        container.plainName = fqn;
        container.cls = outerFqn;
        container.kind = containerKind(cls.getKind());
        container.startChar = start;
        container.endChar = end;
        container.isAbstract = false;
        symbols.add(container);

        for (Tree member : cls.getMembers()) {
            if (member instanceof MethodTree) {
                addMethod((MethodTree) member, fqn, cu, positions, symbols);
            } else if (member instanceof ClassTree) {
                walkContainer((ClassTree) member, fqn, cu, positions, symbols, text);
            }
            // VariableTree (fields) and BlockTree (initialisers): no name to
            // address, skipped — the same posture PHP takes on properties.
        }
    }

    static String containerKind(Tree.Kind kind) {
        switch (kind) {
            case INTERFACE: return "interface";
            case ENUM: return "enum";
            case RECORD: return "record";
            case ANNOTATION_TYPE: return "@interface";
            default: return "class";
        }
    }

    static void addMethod(MethodTree method, String clsFqn, CompilationUnitTree cu,
                          SourcePositions positions, List<Sym> symbols) {
        long start = positions.getStartPosition(cu, method);
        long end = positions.getEndPosition(cu, method);
        if (start < 0 || end < 0) return;

        String rawName = method.getName().toString();
        // A constructor's Tree name is the literal token "<init>" — not
        // addressable by that name, since no source file ever spells it.
        // The orchestrator writes `Foo.Foo`, reading the class's own name,
        // exactly as it already does for every other symbol.
        boolean isConstructor = rawName.equals("<init>");
        String simpleName = isConstructor
            ? clsFqn.substring(clsFqn.lastIndexOf('.') + 1)
            : rawName;

        Sym sym = new Sym();
        sym.name = simpleName;
        sym.fqn = clsFqn + "." + simpleName;
        sym.plainName = sym.fqn;
        sym.cls = clsFqn;
        sym.kind = "function";
        sym.startChar = start;
        sym.endChar = end;
        sym.isAbstract = method.getBody() == null;

        for (VariableTree param : method.getParameters()) {
            Tree type = param.getType();
            long ts = positions.getStartPosition(cu, type);
            long te = positions.getEndPosition(cu, type);
            // Declared type text, exactly as written — never resolved or
            // erased, since parse() never resolves anything. This is what
            // lets the orchestrator produce the disambiguated fqn itself,
            // by reading the same signature it already has.
            String typeText = (ts >= 0 && te >= 0 && te <= method.toString().length() + te)
                ? sourceSlice(cu, positions, type) : "?";
            sym.paramTypes.add(typeText);
        }

        symbols.add(sym);
    }

    // Slices a tree node's own source text directly from the compilation
    // unit's source, via its positions — used for parameter types, where
    // the literal written text (not a resolved or canonicalised form) is
    // exactly what a caller needs to reproduce the disambiguated fqn.
    static String sourceSlice(CompilationUnitTree cu, SourcePositions positions, Tree node) {
        try {
            CharSequence src = cu.getSourceFile().getCharContent(true);
            long s = positions.getStartPosition(cu, node);
            long e = positions.getEndPosition(cu, node);
            if (s < 0 || e < 0 || e < s) return "?";
            return src.subSequence((int) s, (int) e).toString();
        } catch (IOException e) {
            return "?";
        }
    }

    /**
     * §4.3 — the fix the exploration document said only Java needed
     * (RF-8 found JavaScript's static/instance collision needs the same
     * treatment): when and only when a name is overloaded within its
     * class, the parameter type list becomes part of the fqn. A unique
     * name keeps the plain `Class.method` form untouched, so nothing else
     * about addressing changes shape.
     */
    static void disambiguateOverloads(List<Sym> symbols) {
        Map<String, List<Sym>> byPlainName = new LinkedHashMap<>();
        for (Sym s : symbols) {
            if (!"function".equals(s.kind)) continue;
            byPlainName.computeIfAbsent(s.plainName, k -> new ArrayList<>()).add(s);
        }
        for (List<Sym> group : byPlainName.values()) {
            if (group.size() < 2) continue;
            for (Sym s : group) {
                String params = String.join(", ", s.paramTypes);
                s.fqn = s.plainName + "(" + params + ")";
            }
        }
    }

    // ------------------------------------------------------------ offsets

    static class LineTables {
        long[] charStarts;
        long[] byteStarts;
    }

    /** Builds the char->byte line table, the same shape extract.js builds
     * for UTF-16->byte, generalised: Java's `char` IS a UTF-16 code unit,
     * so this is the identical algorithm applied to a different host
     * language's string type. */
    static LineTables buildLineTables(String text, byte[] buf) {
        List<Long> charStarts = new ArrayList<>();
        List<Long> byteStarts = new ArrayList<>();
        charStarts.add(0L);
        byteStarts.add(0L);
        long charPos = 0, bytePos = 0;
        int i = 0;
        while (i < text.length()) {
            int cp = text.codePointAt(i);
            int charLen = Character.charCount(cp);
            int byteLen = new String(Character.toChars(cp)).getBytes(StandardCharsets.UTF_8).length;
            if (cp == '\n') {
                charPos += charLen;
                bytePos += byteLen;
                charStarts.add(charPos);
                byteStarts.add(bytePos);
            } else {
                charPos += charLen;
                bytePos += byteLen;
            }
            i += charLen;
        }
        LineTables t = new LineTables();
        t.charStarts = toArray(charStarts);
        t.byteStarts = toArray(byteStarts);
        return t;
    }

    static long[] toArray(List<Long> list) {
        long[] arr = new long[list.size()];
        for (int i = 0; i < arr.length; i++) arr[i] = list.get(i);
        return arr;
    }

    static long charToByte(String text, LineTables tables, long charIndex) {
        int lo = 0, hi = tables.charStarts.length - 1;
        while (lo < hi) {
            int mid = (lo + hi + 1) >>> 1;
            if (tables.charStarts[mid] <= charIndex) lo = mid; else hi = mid - 1;
        }
        long lineCharStart = tables.charStarts[lo];
        long lineByteStart = tables.byteStarts[lo];
        String prefix = text.substring((int) lineCharStart, (int) charIndex);
        return lineByteStart + prefix.getBytes(StandardCharsets.UTF_8).length;
    }

    static int lineOf(LineTables tables, long charIndex) {
        int lo = 0, hi = tables.charStarts.length - 1;
        while (lo < hi) {
            int mid = (lo + hi + 1) >>> 1;
            if (tables.charStarts[mid] <= charIndex) lo = mid; else hi = mid - 1;
        }
        return lo + 1; // 1-based
    }

    // ------------------------------------------------------------ preamble

    /**
     * Javadoc is not in the tree: javac discards comments during parse, so
     * there is no node to ask for one. Scanning bytes backwards from the
     * symbol's own start is the same approach PythonAdapter takes for a
     * leading comment run, applied here because annotations and modifiers
     * are already included in `start_byte` (Phase JV-1, probe 2) and do not
     * need this at all — only the block comment above them does.
     */
    static long findDocStart(byte[] buf, long startByte) {
        int i = (int) startByte - 1;
        // Skip whitespace.
        while (i >= 0 && isWhitespace(buf[i])) i--;
        if (i < 1 || buf[i] != '/' || buf[i - 1] != '*') return -1;
        // Walk back to the matching "/*" (or "/**").
        int end = i + 1; // one past the closing '/'
        i -= 2; // step behind the closing "*/"
        while (i >= 1) {
            if (buf[i] == '*' && buf[i - 1] == '/') {
                return i - 1;
            }
            i--;
        }
        return -1; // unterminated on this side — should not happen in valid source
    }

    static boolean isWhitespace(byte b) {
        return b == ' ' || b == '\t' || b == '\n' || b == '\r';
    }

    // ------------------------------------------------------------ self-check

    /**
     * The extraction gate that does not exist anywhere else (mirrors
     * extract.js's own, and extract.php's exit-4 reconstruction check
     * before that). Catches a wrong char<->byte conversion; a wrong tree
     * boundary is `check_extraction`'s job on the Python side, parsing the
     * extracted slice in isolation.
     */
    static String checkExtraction(String text, byte[] buf, LineTables tables, List<Sym> symbols) {
        String reencoded = new String(buf, StandardCharsets.UTF_8);
        if (!reencoded.equals(text)) {
            return "the file does not round-trip through UTF-8 — refusing to trust any offset derived from it";
        }
        List<Sym> sorted = new ArrayList<>(symbols);
        sorted.sort(Comparator.comparingLong(s -> s.startChar));
        for (Sym s : sorted) {
            long startByte = charToByte(text, tables, s.startChar);
            long endByte = charToByte(text, tables, s.endChar);
            String expected;
            try {
                expected = new String(Arrays.copyOfRange(buf, (int) startByte, (int) endByte), StandardCharsets.UTF_8);
            } catch (Exception e) {
                return s.fqn + ": byte range out of bounds — the conversion is wrong for this symbol";
            }
            String actual = text.substring((int) s.startChar, (int) s.endChar);
            if (!expected.equals(actual)) {
                return s.fqn + ": byte slice and char slice disagree — the conversion is wrong for this symbol";
            }
        }
        for (int i = 0; i < sorted.size(); i++) {
            for (int j = i + 1; j < sorted.size(); j++) {
                Sym a = sorted.get(i), b = sorted.get(j);
                if (b.startChar >= a.endChar) break;
                boolean aContainsB = a.startChar <= b.startChar && b.endChar <= a.endChar;
                boolean bContainsA = b.startChar <= a.startChar && a.endChar <= b.endChar;
                if (!aContainsB && !bContainsA) {
                    return a.fqn + " and " + b.fqn + " overlap without either containing the other";
                }
            }
        }
        return null;
    }

    // ------------------------------------------------------------ count

    /**
     * How many symbols a standalone block declares at its own level — the
     * same contract every adapter's count_symbols follows. A bare class
     * member (`void bar() {}`) is not a valid program on its own, so it is
     * wrapped in a probe class, the same device PhpAdapter uses.
     */
    static void countSymbols() throws Exception {
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        byte[] chunk = new byte[8192];
        int n;
        while ((n = System.in.read(chunk)) != -1) bos.write(chunk, 0, n);
        String block = bos.toString("UTF-8");

        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();

        // Attempt 1: a bare top-level type declaration (a whole class,
        // interface, enum or record handed back as a rewrite).
        Integer bare = tryCount(compiler, block, false);
        if (bare != null) {
            System.out.println("{\"count\":" + bare + "}");
            return;
        }

        // Attempt 2: wrap in a probe class, for a bare member.
        Integer probed = tryCount(compiler, "class __BifrostProbe { " + block + " }", true);
        if (probed != null) {
            System.out.println("{\"count\":" + probed + "}");
            return;
        }

        System.err.println("block is not parsable on its own");
        System.exit(5);
    }

    static Integer tryCount(JavaCompiler compiler, String source, boolean isProbe) {
        try {
            String className = isProbe ? "__BifrostProbe" : "__BifrostBlock";
            JavaFileObject file = new SimpleSourceFile(className, source);
            StandardJavaFileManager fm = compiler.getStandardFileManager(null, null, StandardCharsets.UTF_8);
            DiagnosticCollector<JavaFileObject> diagnostics = new DiagnosticCollector<>();
            JavacTask task = (JavacTask) compiler.getTask(
                null, fm, diagnostics, null, null, Collections.singletonList(file));
            CompilationUnitTree cu = task.parse().iterator().next();
            for (Diagnostic<? extends JavaFileObject> d : diagnostics.getDiagnostics()) {
                if (d.getKind() == Diagnostic.Kind.ERROR) return null;
            }
            if (isProbe) {
                for (Tree typeDecl : cu.getTypeDecls()) {
                    if (typeDecl instanceof ClassTree) {
                        int count = 0;
                        for (Tree member : ((ClassTree) typeDecl).getMembers()) {
                            if (member instanceof MethodTree || member instanceof ClassTree) count++;
                        }
                        return count;
                    }
                }
                return 0;
            } else {
                return cu.getTypeDecls().size();
            }
        } catch (Exception e) {
            return null;
        }
    }

    /** An in-memory JavaFileObject, since a bare block has no file of its
     * own — the probe class (or the bare block itself) exists only long
     * enough to be parsed. */
    static class SimpleSourceFile extends SimpleJavaFileObject {
        final String code;
        SimpleSourceFile(String className, String code) {
            super(URI.create("string:///" + className + ".java"), Kind.SOURCE);
            this.code = code;
        }
        public CharSequence getCharContent(boolean ignoreEncodingErrors) {
            return code;
        }
    }

    // ------------------------------------------------------------ JSON

    static String renderSymbolsJson(String filePath, int byteLen, List<Sym> symbols,
                                    String text, LineTables tables) {
        StringBuilder sb = new StringBuilder();
        sb.append("{");
        sb.append("\"file\":").append(jsonString(filePath)).append(",");
        sb.append("\"bytes\":").append(byteLen).append(",");
        sb.append("\"n_symbols\":").append(symbols.size()).append(",");
        sb.append("\"symbols\":[");
        for (int i = 0; i < symbols.size(); i++) {
            if (i > 0) sb.append(",");
            Sym s = symbols.get(i);
            long startByte = charToByte(text, tables, s.startChar);
            long endByte = charToByte(text, tables, s.endChar);
            int startLine = lineOf(tables, s.startChar);
            int endLine = lineOf(tables, s.endChar);
            sb.append("{");
            sb.append("\"name\":").append(jsonString(s.name)).append(",");
            sb.append("\"fqn\":").append(jsonString(s.fqn)).append(",");
            sb.append("\"class\":").append(s.cls == null ? "null" : jsonString(s.cls)).append(",");
            sb.append("\"kind\":").append(jsonString(s.kind)).append(",");
            sb.append("\"start_byte\":").append(startByte).append(",");
            sb.append("\"end_byte\":").append(endByte).append(",");
            sb.append("\"start_line\":").append(startLine).append(",");
            sb.append("\"end_line\":").append(endLine).append(",");
            sb.append("\"n_lines\":").append(endLine - startLine + 1).append(",");
            sb.append("\"abstract\":").append(s.isAbstract).append(",");
            sb.append("\"doc_start_byte\":").append(s.docStartByte < 0 ? "null" : String.valueOf(s.docStartByte));
            sb.append("}");
        }
        sb.append("]}");
        return sb.toString();
    }

    static String jsonString(String s) {
        StringBuilder sb = new StringBuilder("\"");
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"': sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                default:
                    if (c < 0x20) {
                        sb.append(String.format("\\u%04x", (int) c));
                    } else {
                        sb.append(c);
                    }
            }
        }
        sb.append("\"");
        return sb.toString();
    }
}
