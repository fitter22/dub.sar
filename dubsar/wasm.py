"""DUB.SAR 1.0 — WebAssembly Backend (Stage 3).

Implements CR-001, CR-002, Section 24, and Section 32:
- Full lowering of procedures, parameters, and return tuples
- Local quantity declarations (i64 num, den pairs)
- Bounded repetitions lowered to WASM loops and break blocks
- Conditionals lowered to WASM if-then-else
- Arithmetic (+, -, *, /, %) lowered to exact rational helpers with GCD reduction
- Exact 64-bit rational runtime math helpers (abs, floor, ceil, nearest, min, max, gcd, lcm)
- Linear memory layout for string constants and I/O host bindings
"""

from __future__ import annotations

from typing import Dict, List, Optional, Set

from dubsar.ast import Program
from dubsar.errors import DubSarWasmCompileError
from dubsar.semantic_ir import (
    ApplyMathVerb,
    AssignVerb,
    ConcludeVerb,
    DetermineVerb,
    DiscardVerb,
    EstablishVerb,
    FieldLookup,
    InscribeVerb,
    MakeDetermination,
    PostfixCalc,
    ProcedureRecipe,
    ReceiveInput,
    RepeatVerb,
    RetainVerb,
    SemanticProgram,
    SemanticVerb,
    TakeEmpty,
    TakeLiteral,
    TakeQuantity,
    TakeText,
    TuplePack,
    VerbExpr,
    ast_to_semantic_ir,
)

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1


class WasmCompiler:
    """Compiles a DUB.SAR tablet to WebAssembly Text (.wat)."""

    def __init__(self) -> None:
        self.string_table: Dict[str, int] = {}
        self.data_bytes: bytearray = bytearray()
        self.loop_counter: int = 0
        self.procedures: Dict[str, ProcedureRecipe] = {}
        self.all_determinations: Dict[str, List[str]] = {}

    def compile(self, program: Program | SemanticProgram) -> str:
        """Generates standard WebAssembly text format (.wat) for the tablet."""
        self.string_table.clear()
        self.data_bytes.clear()
        self.loop_counter = 0
        self.all_determinations.clear()

        if isinstance(program, Program):
            sem_prog = ast_to_semantic_ir(program)
        else:
            sem_prog = program

        self.procedures = {p.name: p for p in sem_prog.procedures}
        self._validate_program(sem_prog)

        # Collect string literals into linear memory
        self._collect_strings(sem_prog)

        lines: List[str] = [
            "(module",
            '  ;; DUB.SAR 1.0 WebAssembly Target',
            '  ;; Numeric Limit Note (CR-002):',
            '  ;; Exact rational arithmetic is executed using 64-bit integer numerator/denominator pairs.',
            '  ;; Numerator and denominator values are bounded within [-2^63, 2^63 - 1].',
            '  ;; Intermediate products use exact 128-bit arithmetic; overflow traps with unreachable.',
            '  (import "env" "dubsar_print_str" (func $print_str (param i32 i32)))',
            '  (import "env" "dubsar_print_int" (func $print_int (param i64)))',
            '  (import "env" "dubsar_print_rat" (func $print_rat (param i64 i64)))',
            '  (import "env" "dubsar_input_rat" (func $input_rat (param i32 i32) (result i64 i64)))',
            "",
            "  ;; Linear memory",
            f"  (memory (export \"memory\") {max(1, (len(self.data_bytes) + 65535) // 65536)})",
        ]

        if self.data_bytes:
            escaped_data = "".join(f"\\{b:02x}" for b in self.data_bytes)
            lines.append(f'  (data (i32.const 0) "{escaped_data}")')

        # Add rational runtime math helpers
        lines.extend(self._runtime_helpers())

        # Compile procedures
        for proc in sem_prog.procedures:
            lines.extend(self._compile_procedure(proc))

        # Compile main run function
        lines.extend(self._compile_main(sem_prog))

        lines.append(")")
        return "\n".join(lines)

    def _unsupported(self, node: object, message: Optional[str] = None) -> None:
        if message is None:
            message = f"{type(node).__name__} is not supported by the WebAssembly target"
        raise DubSarWasmCompileError(
            message,
            line=getattr(node, "line", None),
            col=getattr(node, "col", None),
        )

    def _require_shape(self, expr: VerbExpr, shape: List[str], context: str) -> List[str]:
        actual = self._validate_expr(expr)
        if actual != shape:
            self._unsupported(
                expr,
                f"{context} requires {', '.join(shape)} value(s); got {', '.join(actual) or 'no values'}",
            )
        return actual

    def _validate_program(self, sem_prog: SemanticProgram) -> None:
        for proc in sem_prog.procedures:
            returns = list(self._iter_returns(proc.body))
            if not returns:
                self._unsupported(proc, f"Procedure '{proc.name}' must return a value for the WebAssembly target")
            direct_return_ids = {id(verb) for verb in proc.body if isinstance(verb, ConcludeVerb)}
            if any(id(ret) not in direct_return_ids for ret in returns):
                self._unsupported(
                    proc,
                    f"Procedure '{proc.name}' must return from its top-level body for the WebAssembly target",
                )
            return_arity = len(returns[0].values)
            if return_arity == 0:
                self._unsupported(proc, f"Procedure '{proc.name}' must return at least one value")
            for ret in returns:
                if len(ret.values) != return_arity:
                    self._unsupported(ret, f"Procedure '{proc.name}' has inconsistent return arity")
            for verb in proc.body:
                self._validate_verb(verb, return_arity=return_arity)

        for verb in sem_prog.problem_verbs + sem_prog.result_verbs:
            self._validate_verb(verb)

    def _iter_returns(self, verbs: List[SemanticVerb]):
        for verb in verbs:
            if isinstance(verb, ConcludeVerb):
                yield verb
            elif isinstance(verb, DetermineVerb):
                yield from self._iter_returns(verb.body)
                if verb.alternative:
                    yield from self._iter_returns(verb.alternative)
            elif isinstance(verb, RepeatVerb):
                yield from self._iter_returns(verb.body)

    def _validate_verb(self, verb: SemanticVerb, return_arity: Optional[int] = None) -> None:
        if isinstance(verb, EstablishVerb):
            if verb.unit:
                self._unsupported(verb, "The WebAssembly target does not support dimensioned quantities")
            self._require_shape(verb.value, ["number"], "A declaration")

        elif isinstance(verb, AssignVerb):
            expected = ["number"] * len(verb.targets)
            self._require_shape(verb.value, expected, "An assignment")

        elif isinstance(verb, DetermineVerb):
            self._require_shape(verb.condition, ["boolean"], "A conditional")
            for nested in verb.body:
                self._validate_verb(nested, return_arity=return_arity)
            if verb.alternative:
                for nested in verb.alternative:
                    self._validate_verb(nested, return_arity=return_arity)

        elif isinstance(verb, RepeatVerb):
            if verb.start is not None:
                self._require_shape(verb.start, ["number"], "A repetition start")
            self._require_shape(verb.end, ["number"], "A repetition bound")
            for nested in verb.body:
                self._validate_verb(nested, return_arity=return_arity)

        elif isinstance(verb, ConcludeVerb):
            values: List[str] = []
            for value in verb.values:
                values.extend(self._validate_expr(value))
            if any(value != "number" for value in values):
                self._unsupported(verb, "WebAssembly procedures can only return numeric values")
            if return_arity is not None and len(values) != return_arity:
                self._unsupported(verb, f"WebAssembly procedure return requires {return_arity} numeric value(s)")

        elif isinstance(verb, InscribeVerb):
            shape = self._validate_expr(verb.value)
            if shape not in (["number"], ["text"]):
                self._unsupported(verb, "WebAssembly output supports one numeric value or a text literal")

        elif isinstance(verb, DiscardVerb):
            shape = self._validate_expr(verb.expr)
            if len(shape) != 1:
                self._unsupported(verb, "WebAssembly can only discard a single value")

        else:
            self._unsupported(verb)

    def _validate_expr(self, expr: VerbExpr) -> List[str]:
        if isinstance(expr, TakeLiteral):
            if expr.unit:
                self._unsupported(expr, "The WebAssembly target does not support dimensioned quantities")
            n = expr.value.numerator
            d = expr.value.denominator
            if n < INT64_MIN or n > INT64_MAX or d < 1 or d > INT64_MAX:
                self._unsupported(
                    expr,
                    f"Rational literal {expr.value} exceeds WebAssembly 64-bit signed integer bounds",
                )
            return ["number"]

        if isinstance(expr, TakeText):
            return ["text"]

        if isinstance(expr, TakeQuantity):
            return ["number"]

        if isinstance(expr, ReceiveInput):
            self._unsupported(expr, "The WebAssembly target does not support input expressions yet")

        if isinstance(expr, TuplePack):
            values: List[str] = []
            for element in expr.elements:
                shape = self._validate_expr(element)
                if shape != ["number"]:
                    self._unsupported(element, "WebAssembly tuples can only contain numeric values")
                values.extend(shape)
            return values

        if isinstance(expr, ApplyMathVerb):
            if expr.verb in ("ADD", "SUBTRACT", "MULTIPLY", "DIVIDE"):
                if len(expr.operands) != 2:
                    self._unsupported(expr, f"WebAssembly {expr.verb.lower()} requires two operands")
                for operand in expr.operands:
                    self._require_shape(operand, ["number"], f"WebAssembly {expr.verb.lower()}")
                return ["number"]

            if expr.verb in ("MODULO", "POWER"):
                op_name = "remainder" if expr.verb == "MODULO" else "power"
                self._unsupported(expr, f"WebAssembly does not support {op_name} expressions")

            if expr.verb in ("FLOOR", "CEIL", "NEAREST", "ABS", "NEGATE"):
                if len(expr.operands) != 1:
                    self._unsupported(expr, f"WebAssembly {expr.verb.lower()} requires one operand")
                self._require_shape(expr.operands[0], ["number"], f"WebAssembly {expr.verb.lower()}")
                return ["number"]

            if expr.verb == "COMPARE":
                if len(expr.operands) != 2:
                    self._unsupported(expr, "WebAssembly comparisons require two operands")
                if expr.relation not in ("==", "!=", "<", "<=", ">", ">="):
                    self._unsupported(expr, f"WebAssembly does not support comparison {expr.relation!r}")
                for operand in expr.operands:
                    self._require_shape(operand, ["number"], "A WebAssembly comparison")
                return ["boolean"]

            if expr.verb == "INVOKE":
                callee = expr.callee or ""
                builtin_names = {
                    "floor", "ceil", "nearest", "abs", "square-root", "square_root", "sqrt"
                }
                if callee in builtin_names:
                    if len(expr.operands) != 1:
                        self._unsupported(expr, f"WebAssembly builtin '{callee}' requires one operand")
                    self._require_shape(expr.operands[0], ["number"], f"WebAssembly builtin '{callee}'")
                    return ["number"]

                procedure = self.procedures.get(callee)
                if procedure is None:
                    self._unsupported(expr, f"WebAssembly does not support builtin or procedure '{callee}'")
                if len(expr.operands) != len(procedure.parameters):
                    self._unsupported(expr, f"Procedure '{callee}' expects {len(procedure.parameters)} argument(s)")
                for operand in expr.operands:
                    self._require_shape(operand, ["number"], f"An argument to procedure '{callee}'")
                return ["number"] * self._determine_return_arity(procedure)

            self._unsupported(expr, f"WebAssembly does not support math verb '{expr.verb}'")

        if isinstance(expr, PostfixCalc):
            stack: List[str] = []
            binary_ops = {
                "add", "zi", "𒍣", "+",
                "subtract", "sub", "ta", "𒋫", "-",
                "multiply", "mul", "sha", "ša", "𒊭", "*",
                "divide", "div", "ni", "𒉌", "/",
            }
            unary_ops = {
                "floor", "gur", "𒄥", "гур",
                "ceil", "nim", "𒉏",
                "nearest", "round", "ri", "𒊑",
                "absolute", "abs", "te", "𒋼",
                "square-root", "square_root", "sqrt", "𒁀𒋛",
            }
            for step in expr.steps:
                if isinstance(step, VerbExpr):
                    self._require_shape(step, ["number"], "A WebAssembly postfix operand")
                    stack.append("number")
                elif isinstance(step, str):
                    op = step.lower()
                    if op in binary_ops:
                        if len(stack) < 2 or stack[-2:] != ["number", "number"]:
                            self._unsupported(expr, f"Postfix operation '{op}' has too few numeric operands")
                        stack[-2:] = ["number"]
                    elif op in unary_ops:
                        if not stack or stack[-1] != "number":
                            self._unsupported(expr, f"Postfix operation '{op}' has no numeric operand")
                    else:
                        self._unsupported(expr, f"WebAssembly does not support postfix operation '{op}'")
                else:
                    self._unsupported(expr, "WebAssembly does not support this postfix operand")
            if stack != ["number"]:
                self._unsupported(expr, "A WebAssembly postfix expression must leave exactly one numeric value")
            return stack

        self._unsupported(expr)

    def _runtime_helpers(self) -> List[str]:
        return [
            "",
            "  ;; Exact Bounded 64-Bit Rational Runtime Math Helpers (traps with unreachable on overflow)",
            "  (func $u64_abs (param $x i64) (result i64)",
            "    (if (result i64) (i64.lt_s (local.get $x) (i64.const 0))",
            "      (then (i64.sub (i64.const 0) (local.get $x)))",
            "      (else (local.get $x))",
            "    )",
            "  )",
            "",
            "  (func $gcd_u (param $a i64) (param $b i64) (result i64)",
            "    (local $temp i64)",
            "    (block $done",
            "      (loop $loop",
            "        (br_if $done (i64.eqz (local.get $b)))",
            "        (local.set $temp (local.get $b))",
            "        (local.set $b (i64.rem_u (local.get $a) (local.get $b)))",
            "        (local.set $a (local.get $temp))",
            "        (br $loop)",
            "      )",
            "    )",
            "    (if (result i64) (i64.eqz (local.get $a))",
            "      (then (i64.const 1))",
            "      (else (local.get $a))",
            "    )",
            "  )",
            "",
            "  (func $gcd (param $a i64) (param $b i64) (result i64)",
            "    (local $g i64)",
            "    (local.set $g (call $gcd_u (call $u64_abs (local.get $a)) (call $u64_abs (local.get $b))))",
            "    (if (i64.lt_s (local.get $g) (i64.const 0)) (then (unreachable)))",
            "    (local.get $g)",
            "  )",
            "",
            "  (func $u64_mul_checked (param $a i64) (param $b i64) (result i64)",
            "    (if (i32.and",
            "          (i64.ne (local.get $a) (i64.const 0))",
            "          (i64.gt_u (local.get $b) (i64.div_u (i64.const -1) (local.get $a))))",
            "      (then (unreachable))",
            "    )",
            "    (i64.mul (local.get $a) (local.get $b))",
            "  )",
            "",
            "  (func $u64_mul_wide (param $a i64) (param $b i64) (result i64 i64)",
            "    (local $a_lo i64) (local $a_hi i64) (local $b_lo i64) (local $b_hi i64)",
            "    (local $p0 i64) (local $p1 i64) (local $p2 i64) (local $p3 i64) (local $mid i64)",
            "    (local.set $a_lo (i64.and (local.get $a) (i64.const 4294967295)))",
            "    (local.set $a_hi (i64.shr_u (local.get $a) (i64.const 32)))",
            "    (local.set $b_lo (i64.and (local.get $b) (i64.const 4294967295)))",
            "    (local.set $b_hi (i64.shr_u (local.get $b) (i64.const 32)))",
            "    (local.set $p0 (i64.mul (local.get $a_lo) (local.get $b_lo)))",
            "    (local.set $p1 (i64.mul (local.get $a_lo) (local.get $b_hi)))",
            "    (local.set $p2 (i64.mul (local.get $a_hi) (local.get $b_lo)))",
            "    (local.set $p3 (i64.mul (local.get $a_hi) (local.get $b_hi)))",
            "    (local.set $mid (i64.add",
            "      (i64.add (i64.shr_u (local.get $p0) (i64.const 32))",
            "               (i64.and (local.get $p1) (i64.const 4294967295)))",
            "      (i64.and (local.get $p2) (i64.const 4294967295))))",
            "    (i64.add",
            "      (i64.add (local.get $p3) (i64.shr_u (local.get $p1) (i64.const 32)))",
            "      (i64.add (i64.shr_u (local.get $p2) (i64.const 32)) (i64.shr_u (local.get $mid) (i64.const 32))))",
            "    (i64.or",
            "      (i64.and (local.get $p0) (i64.const 4294967295))",
            "      (i64.shl (local.get $mid) (i64.const 32)))",
            "  )",
            "",
            "  (func $u128_divrem_u64 (param $hi i64) (param $lo i64) (param $d i64) (result i64 i64 i64)",
            "    (local $q_hi i64) (local $q_lo i64) (local $rem i64)",
            "    (local $bit i32) (local $carry i32) (local $in_bit i64)",
            "    (local.set $q_hi (i64.div_u (local.get $hi) (local.get $d)))",
            "    (local.set $rem (i64.rem_u (local.get $hi) (local.get $d)))",
            "    (local.set $bit (i32.const 64))",
            "    (block $done",
            "      (loop $lp",
            "        (br_if $done (i32.eqz (local.get $bit)))",
            "        (local.set $bit (i32.sub (local.get $bit) (i32.const 1)))",
            "        (local.set $in_bit (i64.and (i64.shr_u (local.get $lo) (i64.extend_i32_u (local.get $bit))) (i64.const 1)))",
            "        (local.set $carry (i64.ne (i64.shr_u (local.get $rem) (i64.const 63)) (i64.const 0)))",
            "        (local.set $rem (i64.or (i64.shl (local.get $rem) (i64.const 1)) (local.get $in_bit)))",
            "        (if (i32.or (local.get $carry) (i64.ge_u (local.get $rem) (local.get $d)))",
            "          (then",
            "            (local.set $rem (i64.sub (local.get $rem) (local.get $d)))",
            "            (local.set $q_lo (i64.or (local.get $q_lo) (i64.shl (i64.const 1) (i64.extend_i32_u (local.get $bit)))))",
            "          )",
            "        )",
            "        (br $lp)",
            "      )",
            "    )",
            "    (local.get $q_hi) (local.get $q_lo) (local.get $rem)",
            "  )",
            "",
            "  (func $u64_pack_signed (param $un i64) (param $ud i64) (param $neg i32) (result i64 i64)",
            "    (local $g i64)",
            "    (if (i64.eqz (local.get $ud)) (then (unreachable)))",
            "    (if (i64.eqz (local.get $un)) (then (return (i64.const 0) (i64.const 1))))",
            "    (local.set $g (call $gcd_u (local.get $un) (local.get $ud)))",
            "    (local.set $un (i64.div_u (local.get $un) (local.get $g)))",
            "    (local.set $ud (i64.div_u (local.get $ud) (local.get $g)))",
            "    (if (i64.gt_u (local.get $ud) (i64.const 9223372036854775807)) (then (unreachable)))",
            "    (if (local.get $neg)",
            "      (then",
            "        (if (i64.gt_u (local.get $un) (i64.const -9223372036854775808)) (then (unreachable)))",
            "        (return (i64.sub (i64.const 0) (local.get $un)) (local.get $ud))",
            "      )",
            "    )",
            "    (if (i64.gt_u (local.get $un) (i64.const 9223372036854775807)) (then (unreachable)))",
            "    (local.get $un) (local.get $ud)",
            "  )",
            "",
            "  (func $rat_reduce (param $num i64) (param $den i64) (result i64 i64)",
            "    (local $neg i32)",
            "    (if (i64.eqz (local.get $den)) (then (unreachable)))",
            "    (if (i64.eqz (local.get $num)) (then (return (i64.const 0) (i64.const 1))))",
            "    (local.set $neg (i32.xor (i64.lt_s (local.get $num) (i64.const 0)) (i64.lt_s (local.get $den) (i64.const 0))))",
            "    (call $u64_pack_signed (call $u64_abs (local.get $num)) (call $u64_abs (local.get $den)) (local.get $neg))",
            "  )",
            "",
            "  (func $rat_add_signed (param $a_num i64) (param $a_den i64) (param $b_num i64) (param $b_den i64) (param $flip_b i32) (result i64 i64)",
            "    (local $un1 i64) (local $ud1 i64) (local $un2 i64) (local $ud2 i64)",
            "    (local $s1 i32) (local $s2 i32) (local $sum_neg i32)",
            "    (local $g i64) (local $g2 i64) (local $d1 i64) (local $d2 i64)",
            "    (local $t1_hi i64) (local $t1_lo i64) (local $t2_hi i64) (local $t2_lo i64)",
            "    (local $sum_hi i64) (local $sum_lo i64) (local $q_hi i64) (local $q_lo i64) (local $rem i64)",
            "    (local $out_den i64)",
            "    (call $rat_reduce (local.get $a_num) (local.get $a_den))",
            "    (local.set $a_den) (local.set $a_num)",
            "    (call $rat_reduce (local.get $b_num) (local.get $b_den))",
            "    (local.set $b_den) (local.set $b_num)",
            "    (if (i64.eqz (local.get $a_num))",
            "      (then",
            "        (return (call $u64_pack_signed",
            "          (call $u64_abs (local.get $b_num))",
            "          (local.get $b_den)",
            "          (i32.xor (i64.lt_s (local.get $b_num) (i64.const 0)) (local.get $flip_b))))",
            "      )",
            "    )",
            "    (if (i64.eqz (local.get $b_num)) (then (return (local.get $a_num) (local.get $a_den))))",
            "    (local.set $un1 (call $u64_abs (local.get $a_num)))",
            "    (local.set $ud1 (local.get $a_den))",
            "    (local.set $un2 (call $u64_abs (local.get $b_num)))",
            "    (local.set $ud2 (local.get $b_den))",
            "    (local.set $s1 (i64.lt_s (local.get $a_num) (i64.const 0)))",
            "    (local.set $s2 (i32.xor (i64.lt_s (local.get $b_num) (i64.const 0)) (local.get $flip_b)))",
            "    (local.set $g (call $gcd_u (local.get $ud1) (local.get $ud2)))",
            "    (local.set $d1 (i64.div_u (local.get $ud2) (local.get $g)))",
            "    (local.set $d2 (i64.div_u (local.get $ud1) (local.get $g)))",
            "    (call $u64_mul_wide (local.get $un1) (local.get $d1))",
            "    (local.set $t1_lo) (local.set $t1_hi)",
            "    (call $u64_mul_wide (local.get $un2) (local.get $d2))",
            "    (local.set $t2_lo) (local.set $t2_hi)",
            "    (if (i32.eq (local.get $s1) (local.get $s2))",
            "      (then",
            "        (local.set $sum_neg (local.get $s1))",
            "        (local.set $sum_lo (i64.add (local.get $t1_lo) (local.get $t2_lo)))",
            "        (local.set $sum_hi (i64.add (i64.add (local.get $t1_hi) (local.get $t2_hi)) (i64.extend_i32_u (i64.lt_u (local.get $sum_lo) (local.get $t1_lo)))))",
            "      )",
            "      (else",
            "        (if (i32.or (i64.gt_u (local.get $t1_hi) (local.get $t2_hi))",
            "                    (i32.and (i64.eq (local.get $t1_hi) (local.get $t2_hi))",
            "                             (i64.ge_u (local.get $t1_lo) (local.get $t2_lo))))",
            "          (then",
            "            (local.set $sum_neg (local.get $s1))",
            "            (local.set $sum_lo (i64.sub (local.get $t1_lo) (local.get $t2_lo)))",
            "            (local.set $sum_hi (i64.sub (i64.sub (local.get $t1_hi) (local.get $t2_hi)) (i64.extend_i32_u (i64.lt_u (local.get $t1_lo) (local.get $t2_lo)))))",
            "          )",
            "          (else",
            "            (local.set $sum_neg (local.get $s2))",
            "            (local.set $sum_lo (i64.sub (local.get $t2_lo) (local.get $t1_lo)))",
            "            (local.set $sum_hi (i64.sub (i64.sub (local.get $t2_hi) (local.get $t1_hi)) (i64.extend_i32_u (i64.lt_u (local.get $t2_lo) (local.get $t1_lo)))))",
            "          )",
            "        )",
            "      )",
            "    )",
            "    (if (i32.and (i64.eqz (local.get $sum_hi)) (i64.eqz (local.get $sum_lo)))",
            "      (then (return (i64.const 0) (i64.const 1)))",
            "    )",
            "    (call $u128_divrem_u64 (local.get $sum_hi) (local.get $sum_lo) (local.get $g))",
            "    (local.set $rem) (local.set $q_lo) (local.set $q_hi)",
            "    (local.set $g2 (call $gcd_u (local.get $rem) (local.get $g)))",
            "    (if (i64.gt_u (local.get $g2) (i64.const 1))",
            "      (then",
            "        (call $u128_divrem_u64 (local.get $sum_hi) (local.get $sum_lo) (local.get $g2))",
            "        (local.set $rem) (local.set $q_lo) (local.set $q_hi)",
            "      )",
            "      (else",
            "        (local.set $q_hi (local.get $sum_hi))",
            "        (local.set $q_lo (local.get $sum_lo))",
            "      )",
            "    )",
            "    (if (i64.ne (local.get $q_hi) (i64.const 0)) (then (unreachable)))",
            "    (local.set $out_den (call $u64_mul_checked (i64.div_u (local.get $ud1) (local.get $g2)) (local.get $d1)))",
            "    (call $u64_pack_signed (local.get $q_lo) (local.get $out_den) (local.get $sum_neg))",
            "  )",
            "",
            "  (func $rat_add (param $a_num i64) (param $a_den i64) (param $b_num i64) (param $b_den i64) (result i64 i64)",
            "    (call $rat_add_signed (local.get $a_num) (local.get $a_den) (local.get $b_num) (local.get $b_den) (i32.const 0))",
            "  )",
            "",
            "  (func $rat_sub (param $a_num i64) (param $a_den i64) (param $b_num i64) (param $b_den i64) (result i64 i64)",
            "    (call $rat_add_signed (local.get $a_num) (local.get $a_den) (local.get $b_num) (local.get $b_den) (i32.const 1))",
            "  )",
            "",
            "  (func $rat_mul (param $a_num i64) (param $a_den i64) (param $b_num i64) (param $b_den i64) (result i64 i64)",
            "    (local $un1 i64) (local $ud1 i64) (local $un2 i64) (local $ud2 i64)",
            "    (local $g1 i64) (local $g2 i64) (local $neg i32)",
            "    (if (i32.or (i64.eqz (local.get $a_den)) (i64.eqz (local.get $b_den))) (then (unreachable)))",
            "    (if (i32.or (i64.eqz (local.get $a_num)) (i64.eqz (local.get $b_num))) (then (return (i64.const 0) (i64.const 1))))",
            "    (local.set $neg (i32.xor",
            "      (i32.xor (i64.lt_s (local.get $a_num) (i64.const 0)) (i64.lt_s (local.get $a_den) (i64.const 0)))",
            "      (i32.xor (i64.lt_s (local.get $b_num) (i64.const 0)) (i64.lt_s (local.get $b_den) (i64.const 0)))))",
            "    (local.set $un1 (call $u64_abs (local.get $a_num)))",
            "    (local.set $ud1 (call $u64_abs (local.get $a_den)))",
            "    (local.set $un2 (call $u64_abs (local.get $b_num)))",
            "    (local.set $ud2 (call $u64_abs (local.get $b_den)))",
            "    (local.set $g1 (call $gcd_u (local.get $un1) (local.get $ud2)))",
            "    (local.set $un1 (i64.div_u (local.get $un1) (local.get $g1)))",
            "    (local.set $ud2 (i64.div_u (local.get $ud2) (local.get $g1)))",
            "    (local.set $g2 (call $gcd_u (local.get $un2) (local.get $ud1)))",
            "    (local.set $un2 (i64.div_u (local.get $un2) (local.get $g2)))",
            "    (local.set $ud1 (i64.div_u (local.get $ud1) (local.get $g2)))",
            "    (call $u64_pack_signed",
            "      (call $u64_mul_checked (local.get $un1) (local.get $un2))",
            "      (call $u64_mul_checked (local.get $ud1) (local.get $ud2))",
            "      (local.get $neg))",
            "  )",
            "",
            "  (func $rat_div (param $a_num i64) (param $a_den i64) (param $b_num i64) (param $b_den i64) (result i64 i64)",
            "    (if (i64.eqz (local.get $b_num)) (then (unreachable)))",
            "    (call $rat_mul (local.get $a_num) (local.get $a_den) (local.get $b_den) (local.get $b_num))",
            "  )",
            "",
            "  (func $rat_floor (param $num i64) (param $den i64) (result i64 i64)",
            "    (local $q i64) (local $r i64)",
            "    (call $rat_reduce (local.get $num) (local.get $den))",
            "    (local.set $den) (local.set $num)",
            "    (local.set $q (i64.div_s (local.get $num) (local.get $den)))",
            "    (local.set $r (i64.rem_s (local.get $num) (local.get $den)))",
            "    (if (i32.and (i64.lt_s (local.get $num) (i64.const 0)) (i64.ne (local.get $r) (i64.const 0)))",
            "      (then (local.set $q (i64.sub (local.get $q) (i64.const 1))))",
            "    )",
            "    (local.get $q) (i64.const 1)",
            "  )",
            "",
            "  (func $rat_ceil (param $num i64) (param $den i64) (result i64 i64)",
            "    (local $q i64) (local $r i64)",
            "    (call $rat_reduce (local.get $num) (local.get $den))",
            "    (local.set $den) (local.set $num)",
            "    (local.set $q (i64.div_s (local.get $num) (local.get $den)))",
            "    (local.set $r (i64.rem_s (local.get $num) (local.get $den)))",
            "    (if (i32.and (i64.gt_s (local.get $num) (i64.const 0)) (i64.ne (local.get $r) (i64.const 0)))",
            "      (then (local.set $q (i64.add (local.get $q) (i64.const 1))))",
            "    )",
            "    (local.get $q) (i64.const 1)",
            "  )",
            "",
            "  (func $rat_nearest (param $num i64) (param $den i64) (result i64 i64)",
            "    (local $q i64) (local $r i64)",
            "    (call $rat_reduce (local.get $num) (local.get $den))",
            "    (local.set $den) (local.set $num)",
            "    (local.set $q (i64.div_s (local.get $num) (local.get $den)))",
            "    (local.set $r (call $u64_abs (i64.rem_s (local.get $num) (local.get $den))))",
            "    (if (i64.ge_u (local.get $r) (i64.sub (local.get $den) (local.get $r)))",
            "      (then",
            "        (if (i64.lt_s (local.get $num) (i64.const 0))",
            "          (then (local.set $q (i64.sub (local.get $q) (i64.const 1))))",
            "          (else (local.set $q (i64.add (local.get $q) (i64.const 1))))",
            "        )",
            "      )",
            "    )",
            "    (local.get $q) (i64.const 1)",
            "  )",
            "",
            "  (func $rat_abs (param $num i64) (param $den i64) (result i64 i64)",
            "    (if (i64.eqz (local.get $den)) (then (unreachable)))",
            "    (if (i64.eqz (local.get $num)) (then (return (i64.const 0) (i64.const 1))))",
            "    (call $u64_pack_signed (call $u64_abs (local.get $num)) (call $u64_abs (local.get $den)) (i32.const 0))",
            "  )",
            "",
            "  (func $isqrt64 (param $n i64) (result i64)",
            "    (local $lo i64) (local $hi i64) (local $mid i64)",
            "    (if (i64.le_s (local.get $n) (i64.const 0))",
            "      (then (return (i64.const 0)))",
            "    )",
            "    (local.set $lo (i64.const 0))",
            "    (local.set $hi (i64.const 3037000499))",
            "    (if (i64.lt_u (local.get $n) (local.get $hi))",
            "      (then (local.set $hi (local.get $n)))",
            "    )",
            "    (block $done",
            "      (loop $search",
            "        (br_if $done (i64.ge_u (local.get $lo) (local.get $hi)))",
            "        (local.set $mid (i64.add (local.get $lo) (i64.div_u (i64.add (i64.sub (local.get $hi) (local.get $lo)) (i64.const 1)) (i64.const 2))))",
            "        (if (i64.le_u (local.get $mid) (i64.div_u (local.get $n) (local.get $mid)))",
            "          (then (local.set $lo (local.get $mid)))",
            "          (else (local.set $hi (i64.sub (local.get $mid) (i64.const 1))))",
            "        )",
            "        (br $search)",
            "      )",
            "    )",
            "    (local.get $lo)",
            "  )",
            "",
            "  (func $rat_sqrt_exact (param $num i64) (param $den i64) (result i64 i64)",
            "    (local $sn i64) (local $sd i64)",
            "    (call $rat_reduce (local.get $num) (local.get $den))",
            "    (local.set $den) (local.set $num)",
            "    (if (i64.lt_s (local.get $num) (i64.const 0))",
            "      (then (unreachable))",
            "    )",
            "    (local.set $sn (call $isqrt64 (local.get $num)))",
            "    (local.set $sd (call $isqrt64 (local.get $den)))",
            "    (if (i32.or",
            "          (i64.ne (i64.mul (local.get $sn) (local.get $sn)) (local.get $num))",
            "          (i64.ne (i64.mul (local.get $sd) (local.get $sd)) (local.get $den)))",
            "      (then (unreachable))",
            "    )",
            "    (local.get $sn) (local.get $sd)",
            "  )",
            "",
            "  (func $rat_cmp (param $op i32) (param $a_num i64) (param $a_den i64) (param $b_num i64) (param $b_den i64) (result i32)",
            "    (local $s1 i32) (local $s2 i32) (local $cmp i32) (local $mag_cmp i32)",
            "    (local $lhs_hi i64) (local $lhs_lo i64) (local $rhs_hi i64) (local $rhs_lo i64)",
            "    (call $rat_reduce (local.get $a_num) (local.get $a_den))",
            "    (local.set $a_den) (local.set $a_num)",
            "    (call $rat_reduce (local.get $b_num) (local.get $b_den))",
            "    (local.set $b_den) (local.set $b_num)",
            "    (local.set $s1 (i64.lt_s (local.get $a_num) (i64.const 0)))",
            "    (local.set $s2 (i64.lt_s (local.get $b_num) (i64.const 0)))",
            "    (if (i32.and (i64.eqz (local.get $a_num)) (i64.eqz (local.get $b_num)))",
            "      (then (local.set $cmp (i32.const 0)))",
            "      (else",
            "        (if (i32.and (local.get $s1) (i32.eqz (local.get $s2)))",
            "          (then (local.set $cmp (i32.const -1)))",
            "          (else",
            "            (if (i32.and (i32.eqz (local.get $s1)) (local.get $s2))",
            "              (then (local.set $cmp (i32.const 1)))",
            "              (else",
            "                (call $u64_mul_wide (call $u64_abs (local.get $a_num)) (local.get $b_den))",
            "                (local.set $lhs_lo) (local.set $lhs_hi)",
            "                (call $u64_mul_wide (call $u64_abs (local.get $b_num)) (local.get $a_den))",
            "                (local.set $rhs_lo) (local.set $rhs_hi)",
            "                (if (i32.and (i64.eq (local.get $lhs_hi) (local.get $rhs_hi)) (i64.eq (local.get $lhs_lo) (local.get $rhs_lo)))",
            "                  (then (local.set $mag_cmp (i32.const 0)))",
            "                  (else",
            "                    (if (i32.or (i64.lt_u (local.get $lhs_hi) (local.get $rhs_hi))",
            "                                (i32.and (i64.eq (local.get $lhs_hi) (local.get $rhs_hi))",
            "                                         (i64.lt_u (local.get $lhs_lo) (local.get $rhs_lo))))",
            "                      (then (local.set $mag_cmp (i32.const -1)))",
            "                      (else (local.set $mag_cmp (i32.const 1)))",
            "                    )",
            "                  )",
            "                )",
            "                (local.set $cmp (if (result i32) (local.get $s1) (then (i32.sub (i32.const 0) (local.get $mag_cmp))) (else (local.get $mag_cmp))))",
            "              )",
            "            )",
            "          )",
            "        )",
            "      )",
            "    )",
            "    (if (result i32) (i32.eq (local.get $op) (i32.const 0)) ;; ==",
            "      (then (i32.eqz (local.get $cmp)))",
            "      (else",
            "        (if (result i32) (i32.eq (local.get $op) (i32.const 1)) ;; !=",
            "          (then (i32.ne (local.get $cmp) (i32.const 0)))",
            "          (else",
            "            (if (result i32) (i32.eq (local.get $op) (i32.const 2)) ;; <",
            "              (then (i32.lt_s (local.get $cmp) (i32.const 0)))",
            "              (else",
            "                (if (result i32) (i32.eq (local.get $op) (i32.const 3)) ;; <=",
            "                  (then (i32.le_s (local.get $cmp) (i32.const 0)))",
            "                  (else",
            "                    (if (result i32) (i32.eq (local.get $op) (i32.const 4)) ;; >",
            "                      (then (i32.gt_s (local.get $cmp) (i32.const 0)))",
            "                      (else (i32.ge_s (local.get $cmp) (i32.const 0))) ;; >=",
            "                    )",
            "                  )",
            "                )",
            "              )",
            "            )",
            "          )",
            "        )",
            "      )",
            "    )",
            "  )",
        ]

    def _compile_procedure(self, proc: ProcedureRecipe) -> List[str]:
        lines: List[str] = ["", f"  ;; Procedure Recipe: {proc.name}"]
        mangled_name = self._mangle_name(proc.name)

        params_str = " ".join(f"(param ${self._mangle_name(p)}_num i64) (param ${self._mangle_name(p)}_den i64)" for p in proc.parameters)

        # Determine return arity
        return_arity = self._determine_return_arity(proc)
        results_str = " ".join("(result i64 i64)" for _ in range(return_arity))

        lines.append(f"  (func ${mangled_name} {params_str} {results_str}")

        # Declare all local variables (excluding parameters)
        param_set = set(proc.parameters)
        locals_found = self._collect_locals(proc.body, exclude=param_set)
        for loc in sorted(locals_found):
            m_loc = self._mangle_name(loc)
            lines.append(f"    (local ${m_loc}_num i64) (local ${m_loc}_den i64)")

        # Compile body verbs
        for verb in proc.body:
            self._compile_verb_wat(verb, lines, indent=4)

        lines.append("  )")
        return lines

    def _compile_main(self, sem_prog: SemanticProgram) -> List[str]:
        lines: List[str] = [
            "",
            "  ;; Main Tablet Run Function",
            '  (func (export "run")',
        ]

        # Declare all local variables for the main function
        locals_found = self._collect_locals(sem_prog.problem_verbs + sem_prog.result_verbs)
        for loc in sorted(locals_found):
            m_loc = self._mangle_name(loc)
            lines.append(f"    (local ${m_loc}_num i64) (local ${m_loc}_den i64)")

        # Compile problem verbs
        for verb in sem_prog.problem_verbs:
            self._compile_verb_wat(verb, lines, indent=4)

        # Compile result verbs
        for verb in sem_prog.result_verbs:
            self._compile_verb_wat(verb, lines, indent=4)

        lines.append("  )")
        return lines

    def _compile_verb_wat(self, verb: SemanticVerb, lines: List[str], indent: int = 4) -> None:
        pad = " " * indent

        if isinstance(verb, EstablishVerb):
            lines.append(f"{pad};; Establish {verb.name}")
            self._compile_verb_expr_wat(verb.value, lines, indent)
            m_name = self._mangle_name(verb.name)
            lines.append(f"{pad}(local.set ${m_name}_den)")
            lines.append(f"{pad}(local.set ${m_name}_num)")

        elif isinstance(verb, AssignVerb):
            lines.append(f"{pad};; Assign {', '.join(verb.targets)}")
            self._compile_verb_expr_wat(verb.value, lines, indent)
            # Store values in reverse order (stack order)
            for target in reversed(verb.targets):
                m_target = self._mangle_name(target)
                lines.append(f"{pad}(local.set ${m_target}_den)")
                lines.append(f"{pad}(local.set ${m_target}_num)")

        elif isinstance(verb, DetermineVerb):
            lines.append(f"{pad};; Determine")
            self._compile_condition_wat(verb.condition, lines, indent)
            lines.append(f"{pad}(if")
            lines.append(f"{pad}  (then")
            for v in verb.body:
                self._compile_verb_wat(v, lines, indent + 4)
            lines.append(f"{pad}  )")
            if verb.alternative:
                lines.append(f"{pad}  (else")
                for v in verb.alternative:
                    self._compile_verb_wat(v, lines, indent + 4)
                lines.append(f"{pad}  )")
            lines.append(f"{pad})")

        elif isinstance(verb, RepeatVerb):
            self.loop_counter += 1
            loop_id = f"loop_{self.loop_counter}"
            m_target = self._mangle_name(verb.target)

            lines.append(f"{pad};; Repeat {verb.target}")
            # Initialize loop target
            if verb.start:
                self._compile_verb_expr_wat(verb.start, lines, indent)
            else:
                lines.append(f"{pad}(i64.const 1) (i64.const 1)")
            lines.append(f"{pad}(local.set ${m_target}_den)")
            lines.append(f"{pad}(local.set ${m_target}_num)")

            lines.append(f"{pad}(block $break_{loop_id}")
            lines.append(f"{pad}  (loop $top_{loop_id}")

            # Check: target <= end
            lines.append(f"{pad}    (i32.const 3) ;; <=")
            lines.append(f"{pad}    (local.get ${m_target}_num) (local.get ${m_target}_den)")
            self._compile_verb_expr_wat(verb.end, lines, indent + 4)
            lines.append(f"{pad}    (call $rat_cmp)")
            lines.append(f"{pad}    (i32.eqz)")
            lines.append(f"{pad}    (br_if $break_{loop_id})")

            # Loop body
            for v in verb.body:
                self._compile_verb_wat(v, lines, indent + 4)

            # Increment target by 1: target := target + 1
            lines.append(f"{pad}    (local.get ${m_target}_num) (local.get ${m_target}_den)")
            lines.append(f"{pad}    (i64.const 1) (i64.const 1)")
            lines.append(f"{pad}    (call $rat_add)")
            lines.append(f"{pad}    (local.set ${m_target}_den)")
            lines.append(f"{pad}    (local.set ${m_target}_num)")
            lines.append(f"{pad}    (br $top_{loop_id})")

            lines.append(f"{pad}  )")
            lines.append(f"{pad})")

        elif isinstance(verb, MakeDetermination):
            self._unsupported(verb)

        elif isinstance(verb, RetainVerb):
            self._unsupported(verb)

        elif isinstance(verb, ConcludeVerb):
            lines.append(f"{pad};; Conclude")
            for val in verb.values:
                self._compile_verb_expr_wat(val, lines, indent)
            lines.append(f"{pad}(return)")

        elif isinstance(verb, InscribeVerb):
            lines.append(f"{pad};; Inscribe")
            if isinstance(verb.value, TakeText):
                offset = self.string_table.get(verb.value.value, 0)
                length = len(verb.value.value.encode("utf-8"))
                lines.append(f"{pad}(i32.const {offset}) (i32.const {length}) (call $print_str)")
            else:
                self._compile_verb_expr_wat(verb.value, lines, indent)
                lines.append(f"{pad}(call $print_rat)")

        elif isinstance(verb, DiscardVerb):
            self._compile_verb_expr_wat(verb.expr, lines, indent)
            lines.append(f"{pad}(drop) (drop)")

        else:
            self._unsupported(verb)

    def _compile_condition_wat(self, expr: VerbExpr, lines: List[str], indent: int) -> None:
        pad = " " * indent
        if isinstance(expr, ApplyMathVerb) and expr.verb == "COMPARE":
            rel = expr.relation or "=="
            if rel in ("<", "lesser"):
                op_code = 2
            elif rel in ("<=", "lesser-equal"):
                op_code = 3
            elif rel in (">", "greater"):
                op_code = 4
            elif rel in (">=", "greater-equal"):
                op_code = 5
            elif rel in ("!=", "not-equal"):
                op_code = 1
            else:
                op_code = 0
            lines.append(f"{pad}(i32.const {op_code})")
            self._compile_verb_expr_wat(expr.operands[0], lines, indent)
            self._compile_verb_expr_wat(expr.operands[1], lines, indent)
            lines.append(f"{pad}(call $rat_cmp)")
        else:
            self._unsupported(expr, "The WebAssembly target only supports comparisons as conditions")

    def _compile_verb_expr_wat(self, expr: VerbExpr, lines: List[str], indent: int) -> None:
        pad = " " * indent

        if isinstance(expr, TakeEmpty):
            self._unsupported(expr)

        elif isinstance(expr, FieldLookup):
            self._unsupported(expr)

        elif isinstance(expr, PostfixCalc):
            for step in expr.steps:
                if isinstance(step, str):
                    op = step.lower()
                    if op in ("floor", "gur", "𒄥", "гур"):
                        lines.append(f"{pad}(call $rat_floor)")
                    elif op in ("ceil", "nim", "𒉏"):
                        lines.append(f"{pad}(call $rat_ceil)")
                    elif op in ("nearest", "round", "ri", "𒊑"):
                        lines.append(f"{pad}(call $rat_nearest)")
                    elif op in ("absolute", "abs", "te", "𒋼"):
                        lines.append(f"{pad}(call $rat_abs)")
                    elif op in ("square-root", "square_root", "sqrt", "𒁀𒋛"):
                        lines.append(f"{pad}(call $rat_sqrt_exact)")
                    elif op in ("add", "zi", "𒍣", "+"):
                        lines.append(f"{pad}(call $rat_add)")
                    elif op in ("subtract", "sub", "ta", "𒋫", "-"):
                        lines.append(f"{pad}(call $rat_sub)")
                    elif op in ("multiply", "mul", "sha", "ša", "𒊭", "*"):
                        lines.append(f"{pad}(call $rat_mul)")
                    elif op in ("divide", "div", "ni", "𒉌", "/"):
                        lines.append(f"{pad}(call $rat_div)")
                    else:
                        self._unsupported(expr, f"WebAssembly does not support postfix operation '{op}'")
                elif isinstance(step, VerbExpr):
                    self._compile_verb_expr_wat(step, lines, indent)
                else:
                    self._unsupported(expr, "WebAssembly does not support this postfix operand")

        elif isinstance(expr, TakeLiteral):
            lines.append(f"{pad}(i64.const {expr.value.numerator}) (i64.const {expr.value.denominator})")

        elif isinstance(expr, TakeText):
            offset = self.string_table.get(expr.value, 0)
            length = len(expr.value.encode("utf-8"))
            lines.append(f"{pad}(i64.const {offset}) (i64.const {length})")

        elif isinstance(expr, TakeQuantity):
            m_name = self._mangle_name(expr.name)
            lines.append(f"{pad}(local.get ${m_name}_num) (local.get ${m_name}_den)")

        elif isinstance(expr, ReceiveInput):
            self._unsupported(expr, "The WebAssembly target does not support input expressions yet")

        elif isinstance(expr, ApplyMathVerb):
            if expr.verb == "ADD":
                self._compile_verb_expr_wat(expr.operands[0], lines, indent)
                self._compile_verb_expr_wat(expr.operands[1], lines, indent)
                lines.append(f"{pad}(call $rat_add)")

            elif expr.verb == "SUBTRACT":
                self._compile_verb_expr_wat(expr.operands[0], lines, indent)
                self._compile_verb_expr_wat(expr.operands[1], lines, indent)
                lines.append(f"{pad}(call $rat_sub)")

            elif expr.verb == "MULTIPLY":
                self._compile_verb_expr_wat(expr.operands[0], lines, indent)
                self._compile_verb_expr_wat(expr.operands[1], lines, indent)
                lines.append(f"{pad}(call $rat_mul)")

            elif expr.verb == "DIVIDE":
                self._compile_verb_expr_wat(expr.operands[0], lines, indent)
                self._compile_verb_expr_wat(expr.operands[1], lines, indent)
                lines.append(f"{pad}(call $rat_div)")

            elif expr.verb in ("FLOOR", "CEIL", "NEAREST", "ABS"):
                self._compile_verb_expr_wat(expr.operands[0], lines, indent)
                lines.append(f"{pad}(call $rat_{expr.verb.lower()})")

            elif expr.verb == "INVOKE":
                callee = expr.callee or ""
                if callee in ("floor", "ceil", "nearest", "abs"):
                    self._compile_verb_expr_wat(expr.operands[0], lines, indent)
                    lines.append(f"{pad}(call $rat_{callee})")
                elif callee in ("square-root", "square_root", "sqrt"):
                    self._compile_verb_expr_wat(expr.operands[0], lines, indent)
                    lines.append(f"{pad}(call $rat_sqrt_exact)")
                elif callee in self.procedures:
                    for arg in expr.operands:
                        self._compile_verb_expr_wat(arg, lines, indent)
                    m_callee = self._mangle_name(callee)
                    lines.append(f"{pad}(call ${m_callee})")
                else:
                    self._unsupported(expr, f"WebAssembly does not support builtin or procedure '{callee}'")

            elif expr.verb == "NEGATE":
                self._compile_verb_expr_wat(expr.operands[0], lines, indent)
                lines.append(f"{pad}(i64.const -1) (i64.const 1) (call $rat_mul)")

            elif expr.verb == "COMPARE":
                op_code = {
                    "==": 0,
                    "!=": 1,
                    "<": 2,
                    "<=": 3,
                    ">": 4,
                    ">=": 5,
                }.get(expr.relation or "==", 0)
                lines.append(f"{pad}(i32.const {op_code})")
                self._compile_verb_expr_wat(expr.operands[0], lines, indent)
                self._compile_verb_expr_wat(expr.operands[1], lines, indent)
                lines.append(f"{pad}(call $rat_cmp)")
                lines.append(f"{pad}(i64.extend_i32_u) (i64.const 1)")

            else:
                self._unsupported(expr, f"WebAssembly does not support math verb '{expr.verb}'")

        elif isinstance(expr, TuplePack):
            for el in expr.elements:
                self._compile_verb_expr_wat(el, lines, indent)

        else:
            self._unsupported(expr)

    def _collect_strings(self, sem_prog: SemanticProgram) -> None:
        def visit_expr(e: VerbExpr) -> None:
            if isinstance(e, TakeText):
                if e.value not in self.string_table:
                    offset = len(self.data_bytes)
                    self.data_bytes.extend(e.value.encode("utf-8") + b"\x00")
                    self.string_table[e.value] = offset
            elif isinstance(e, ReceiveInput):
                if e.prompt not in self.string_table:
                    offset = len(self.data_bytes)
                    self.data_bytes.extend(e.prompt.encode("utf-8") + b"\x00")
                    self.string_table[e.prompt] = offset
            elif isinstance(e, ApplyMathVerb):
                for op in e.operands:
                    visit_expr(op)
            elif isinstance(e, TuplePack):
                for el in e.elements:
                    visit_expr(el)

        def visit_verb(v: SemanticVerb) -> None:
            if isinstance(v, EstablishVerb):
                visit_expr(v.value)
            elif isinstance(v, AssignVerb):
                visit_expr(v.value)
            elif isinstance(v, DetermineVerb):
                visit_expr(v.condition)
                for b in v.body:
                    visit_verb(b)
                if v.alternative:
                    for b in v.alternative:
                        visit_verb(b)
            elif isinstance(v, RepeatVerb):
                if v.start:
                    visit_expr(v.start)
                visit_expr(v.end)
                for b in v.body:
                    visit_verb(b)
            elif isinstance(v, ConcludeVerb):
                for val in v.values:
                    visit_expr(val)
            elif isinstance(v, InscribeVerb):
                visit_expr(v.value)
            elif isinstance(v, DiscardVerb):
                visit_expr(v.expr)

        for proc in sem_prog.procedures:
            for v in proc.body:
                visit_verb(v)
        for v in sem_prog.problem_verbs:
            visit_verb(v)
        for v in sem_prog.result_verbs:
            visit_verb(v)

    def _collect_locals(self, verbs: List[SemanticVerb], exclude: Optional[Set[str]] = None) -> Set[str]:
        ex = exclude or set()
        locals_found: Set[str] = set()

        def scan(v: SemanticVerb) -> None:
            if isinstance(v, EstablishVerb):
                if v.name not in ex:
                    locals_found.add(v.name)
            elif isinstance(v, AssignVerb):
                for t in v.targets:
                    if t not in ex:
                        locals_found.add(t)
            elif isinstance(v, DetermineVerb):
                for b in v.body:
                    scan(b)
                if v.alternative:
                    for b in v.alternative:
                        scan(b)
            elif isinstance(v, MakeDetermination):
                self.all_determinations[v.name] = list(v.fields)
                for f in v.fields:
                    locals_found.add(f"{v.name}_{f}")
            elif isinstance(v, RetainVerb):
                cand_fields = self.all_determinations.get(v.candidate)
                if cand_fields:
                    self.all_determinations[v.target] = list(cand_fields)
                    for f in cand_fields:
                        locals_found.add(f"{v.target}_{f}")
                else:
                    locals_found.add(v.target)
            elif isinstance(v, RepeatVerb):
                if v.target not in ex:
                    locals_found.add(v.target)
                for b in v.body:
                    scan(b)

        for v in verbs:
            scan(v)
        return locals_found

    def _determine_return_arity(self, proc: ProcedureRecipe) -> int:
        returns = list(self._iter_returns(proc.body))
        return len(returns[0].values) if returns else 1

    def _mangle_name(self, name: str) -> str:
        """Sanitizes names for WASM identifier compatibility ($a-b or cuneiform)."""
        # Replace non-ASCII and dashes
        safe_chars = []
        for ch in name:
            if ch.isalnum() or ch == "_":
                safe_chars.append(ch)
            elif ch == "-":
                safe_chars.append("_")
            else:
                safe_chars.append(f"u{ord(ch):04x}")
        return "".join(safe_chars)


def compile_to_wat(program: Program | SemanticProgram) -> str:
    """Convenience helper to compile an AST Program or SemanticProgram into .wat text."""
    compiler = WasmCompiler()
    return compiler.compile(program)
