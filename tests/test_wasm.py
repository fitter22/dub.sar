"""Tests for WebAssembly backend and Tablet Renderer."""

import json
import shutil
import subprocess
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from dubsar.errors import DubSarWasmCompileError
from dubsar.interpreter import Interpreter
from dubsar.lexer import Lexer
from dubsar.numbers import parse_number
from dubsar.parser import Parser
from dubsar.renderer import render_svg, render_terminal_tablet
from dubsar.semantic import SemanticAnalyzer
from dubsar.wasm import compile_to_wat


class TestWasmAndRenderer(unittest.TestCase):
    def setUp(self):
        self.source = """PROBLEM
    a : 10
    output "result:"
    output a
RESULT
    output "done"
"""
        tokens = Lexer(self.source).tokenize()
        self.program = Parser(tokens).parse()

    def test_wasm_generation(self):
        wat = compile_to_wat(self.program)
        self.assertIn("(module", wat)
        self.assertIn('$print_str', wat)
        self.assertIn('$print_int', wat)
        self.assertIn('(func (export "run")', wat)
        self.assertIn('(local.set $a_num)', wat)

    def test_wasm_procedure_and_loop_lowering(self):
        proc_src = """PROBLEM
    total := sum_range(5)
procedure sum_range(n):
    acc : 0
    repeat i 1 to n:
        if i < 3:
            acc := acc + i
    return acc
RESULT
    output total
"""
        tokens = Lexer(proc_src).tokenize()
        prog = Parser(tokens).parse()
        wat = compile_to_wat(prog)
        self.assertIn("(func $sum_range (param $n_num i64) (param $n_den i64) (result i64 i64)", wat)
        self.assertIn("(local $acc_num i64) (local $acc_den i64)", wat)
        self.assertIn("(local $i_num i64) (local $i_den i64)", wat)
        self.assertIn("(block $break_loop_1", wat)
        self.assertIn("(call $rat_add)", wat)
        self.assertIn("(call $rat_cmp)", wat)
        self.assertIn("(if", wat)
        self.assertIn("(call $sum_range)", wat)

    def test_unsupported_features_fail_with_wasm_diagnostic(self):
        unsupported_sources = {
            "remainder": """problem
    value : 10 % 3
result
    output value
""",
            "power": """problem
    value : 2 ** 3
result
    output value
""",
            "dimensioned quantity": """problem
    value : 3 meter
result
    output value
""",
            "empty sentinel": """problem
    value : empty
result
    output 0
""",
            "retention": """problem
    value : 1
    retain value when value < 2
result
    output value
""",
            "working tablet": """problem
    working tab
result
    output 0
""",
            "archive consultation": """problem
    consult tablet reciprocals
result
    output 0
""",
            "input": """problem
    value := ask("value")
result
    output value
""",
            "is predicate": """problem
    value : 1
    if value is empty:
        output value
result
    output 0
""",
            "geometry": """problem
    triangle := 3 4 right-triangle
result
    output 0
""",
        }
        for feature, source in unsupported_sources.items():
            with self.subTest(feature=feature):
                program = Parser(Lexer(source).tokenize()).parse()
                with self.assertRaises(DubSarWasmCompileError) as raised:
                    compile_to_wat(program)
                self.assertIsNotNone(raised.exception.line)
                self.assertIn("WebAssembly", raised.exception.message)

    @unittest.skipUnless(shutil.which("wat2wasm") and shutil.which("node"), "requires wabt and Node.js")
    def test_supported_wat_assembles_and_matches_interpreter(self):
        source = """problem
    a : 10
    b : 20
    sum := a + b
    original, doubled := pair(a)
    postfix_sum := a b add
    negated := -a
    floor_value := floor(3;30)
    ceil_value := ceil(3;30)
    nearest_value := nearest(3;30)
    absolute_value := abs(-a)
    root_value := square-root(25)
    total : 0
    repeat i 1 to 3:
        total := total + i
    if total == 6:
        output "loop"
        output total
procedure pair(n):
    return n, n + n
result
    output sum
    output postfix_sum
    output original
    output doubled
    output negated
    output floor_value
    output ceil_value
    output nearest_value
    output absolute_value
    output root_value
"""
        program = Parser(Lexer(source).tokenize()).parse()
        SemanticAnalyzer().analyze(program)
        expected = Interpreter(output_fn=lambda _: None).run(program)
        wat = compile_to_wat(program)

        node_script = r"""
const fs = require('node:fs');
const output = [];
let instance;
const decoder = new TextDecoder();
const imports = { env: {
  dubsar_print_str: (ptr, len) => output.push({ kind: 'text', value:
    decoder.decode(new Uint8Array(instance.exports.memory.buffer, ptr, len)) }),
  dubsar_print_int: value => output.push({ kind: 'rational', num: String(value), den: '1' }),
  dubsar_print_rat: (num, den) => output.push({ kind: 'rational', num: String(num), den: String(den) }),
  dubsar_input_rat: () => [0n, 1n],
} };
(async () => {
  const loaded = await WebAssembly.instantiate(fs.readFileSync(process.argv[1]), imports);
  instance = loaded.instance;
  instance.exports.run();
  process.stdout.write(JSON.stringify(output));
})().catch(error => { console.error(error); process.exit(1); });
"""
        with tempfile.TemporaryDirectory(prefix="dubsar_wat_exec_") as tmpdir:
            wat_path = Path(tmpdir) / "test.wat"
            wasm_path = Path(tmpdir) / "test.wasm"
            wat_path.write_text(wat, encoding="utf-8")
            assembled = subprocess.run(
                [shutil.which("wat2wasm"), str(wat_path), "-o", str(wasm_path)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(assembled.returncode, 0, assembled.stderr)

            executed = subprocess.run(
                [shutil.which("node"), "-e", node_script, str(wasm_path)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(executed.returncode, 0, executed.stderr)

        actual = json.loads(executed.stdout)
        self.assertEqual(len(actual), len(expected))
        for wasm_value, interpreter_value in zip(actual, expected):
            if wasm_value["kind"] == "text":
                self.assertEqual(wasm_value["value"], interpreter_value)
            else:
                expected_number = parse_number(interpreter_value)
                self.assertEqual(
                    Fraction(int(wasm_value["num"]), int(wasm_value["den"])),
                    Fraction(expected_number.numerator, expected_number.denominator),
                )

    def test_wasm_literal_outside_int64_fails_with_diagnostic(self):
        for literal in ("9223372036854775808", "-9223372036854775809"):
            with self.subTest(literal=literal):
                source = f"""problem
    x : {literal}
result
    output x
"""
                program = Parser(Lexer(source).tokenize()).parse()
                with self.assertRaises(DubSarWasmCompileError) as raised:
                    compile_to_wat(program)
                self.assertIsNotNone(raised.exception.line)
                self.assertIn("64-bit", raised.exception.message)

    @unittest.skipUnless(shutil.which("wat2wasm") and shutil.which("node"), "requires wabt and Node.js")
    def test_wasm_overflow_traps_and_exact_wide_intermediates(self):
        node_script = r"""
const fs = require('node:fs');
const output = [];
const imports = { env: {
  dubsar_print_str: () => {},
  dubsar_print_int: value => output.push({ num: String(value), den: '1' }),
  dubsar_print_rat: (num, den) => output.push({ num: String(num), den: String(den) }),
  dubsar_input_rat: () => [0n, 1n],
} };
(async () => {
  const loaded = await WebAssembly.instantiate(fs.readFileSync(process.argv[1]), imports);
  loaded.instance.exports.run();
  process.stdout.write(JSON.stringify(output));
})().catch(error => { console.error(error.message); process.exit(1); });
"""

        def run_wat(source: str):
            program = Parser(Lexer(source).tokenize()).parse()
            SemanticAnalyzer().analyze(program)
            wat = compile_to_wat(program)
            with tempfile.TemporaryDirectory(prefix="dubsar_wat_ovf_") as tmpdir:
                wat_path = Path(tmpdir) / "test.wat"
                wasm_path = Path(tmpdir) / "test.wasm"
                wat_path.write_text(wat, encoding="utf-8")
                assembled = subprocess.run(
                    [shutil.which("wat2wasm"), str(wat_path), "-o", str(wasm_path)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(assembled.returncode, 0, assembled.stderr)
                return subprocess.run(
                    [shutil.which("node"), "-e", node_script, str(wasm_path)],
                    capture_output=True,
                    text=True,
                )

        # Wide intermediate arithmetic that reduces cleanly inside signed i64 must match interpreter.
        exact_source = """problem
    min_val : -9223372036854775808
    a : 9000000000000000001 / 6
    b : 9000000000000000001 / 10
    diff := a - b
    big_gt : 0
    if a > b:
        big_gt := 1
    big_lt : 0
    if b < a:
        big_lt := 1
    cross_mul := (9223372036854775806 / 3) * (3 / 9223372036854775806)
    near_pos := nearest(9223372036854775806 / 9223372036854775807)
    near_neg := nearest(-9223372036854775806 / 9223372036854775807)
result
    output min_val
    output diff
    output big_gt
    output big_lt
    output cross_mul
    output near_pos
    output near_neg
"""
        executed = run_wat(exact_source)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        actual = json.loads(executed.stdout)
        self.assertEqual(
            [Fraction(int(v["num"]), int(v["den"])) for v in actual],
            [
                Fraction(-9223372036854775808, 1),
                Fraction(9000000000000000001, 15),
                Fraction(1, 1),
                Fraction(1, 1),
                Fraction(1, 1),
                Fraction(1, 1),
                Fraction(-1, 1),
            ],
        )

        # Overflowing operations must trap with unreachable instead of wrapping.
        overflow_cases = {
            "mul": "9223372036854775807 * 2",
            "add": "9223372036854775807 + 1",
            "sub": "-9223372036854775808 - 1",
            "div": "9223372036854775807 / (1 / 2)",
            "den_add": "(1 / 1000000000000) + (1 / 1000000000001)",
            "neg_min": "-(-9223372036854775808)",
            "abs_min": "abs(-9223372036854775808)",
        }
        for name, expr in overflow_cases.items():
            with self.subTest(op=name):
                res = run_wat(f"""problem
    x : {expr}
result
    output x
""")
                self.assertNotEqual(res.returncode, 0, f"{name} should trap, got {res.stdout}")
                self.assertIn("unreachable", res.stderr.lower())

    def test_svg_rendering(self):
        svg = render_svg(self.source, title="TEST TABLET")
        self.assertIn("<svg", svg)
        self.assertIn("</svg>", svg)
        self.assertIn("clayGradient", svg)
        self.assertIn("TEST TABLET", svg)

    def test_terminal_text_rendering(self):
        text = render_terminal_tablet(self.source, title="TERMINAL TABLET")
        self.assertIn("╔", text)
        self.assertIn("╝", text)
        self.assertIn("TERMINAL TABLET", text)

    def test_render_strip_comments(self):
        source_with_comments = """# Scholar comment
𒑰 Cuneiform comment
PROBLEM
    a : 10
RESULT
    output a
"""
        # Test text renderer
        full_text = render_terminal_tablet(source_with_comments)
        self.assertIn("# Scholar comment", full_text)
        self.assertIn("𒑰 Cuneiform comment", full_text)

        stripped_text = render_terminal_tablet(source_with_comments, strip_comments=True)
        self.assertNotIn("# Scholar comment", stripped_text)
        self.assertNotIn("𒑰 Cuneiform comment", stripped_text)
        self.assertIn("PROBLEM", stripped_text)

        # Test SVG renderer
        full_svg = render_svg(source_with_comments)
        self.assertIn("# Scholar comment", full_svg)
        stripped_svg = render_svg(source_with_comments, strip_comments=True)
        self.assertNotIn("# Scholar comment", stripped_svg)
        self.assertNotIn("𒑰 Cuneiform comment", stripped_svg)


if __name__ == "__main__":
    unittest.main()
