"""DUB.SAR 1.0 — Reference Interpreter (Stage 1).

Implements Section 20 (Program Execution), Section 13 (Procedures),
Section 11 (Conditions), Section 12 (Repetitions), and Section 17 (I/O):
- Exact rational evaluation with first-class units
- Lexical environment stack with procedure local frames
- Tablet execution order: procedures -> problem -> result
- Pluggable I/O for interactive terminal, files, or programmatic capture
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from dubsar.archive.archive import SQLiteTabletArchive, TabletArchive
from dubsar.archive.models import (
    TabletReference,
    TabletShape,
    TabletVersionInfo,
)
from dubsar.archive.working import WorkingTablet
from dubsar.ast import (
    AppendEntry,
    ApplyRecipe,
    Assignment,
    BinaryOp,
    CallExpr,
    CompareExpr,
    Conditional,
    ConsultTablet,
    CopyTablet,
    CreateWorkingTablet,
    Declaration,
    DeriveTablet,
    Determination,
    EmptyLiteral,
    Expression,
    ExpressionStatement,
    FieldAccess,
    Identifier,
    InputExpr,
    InscribeTablet,
    IsExpr,
    IterateEntries,
    NumberLiteral,
    OutputStatement,
    PostfixExpr,
    Procedure,
    Program,
    PutEntry,
    RemoveEntry,
    Repetition,
    ReplaceEntry,
    RetainStatement,
    ReturnStatement,
    SeekEntry,
    SequenceLength,
    Statement,
    StringLiteral,
    TabletHistory,
    TakeEntry,
    TupleExpr,
    UnaryOp,
)
from dubsar.builtins import BUILTINS
from dubsar.errors import (
    DubSarConsultationError,
    DubSarEntryNotFoundError,
    DubSarError,
    DubSarImmutableTabletError,
    DubSarInputError,
    DubSarInvalidTabletError,
    DubSarNameError,
    DubSarRangeError,
    DubSarReturnError,
    DubSarSyntaxError,
    DubSarTabletNotFoundError,
    DubSarTypeError,
    DubSarUnitError,
)
from dubsar.geometry import (
    ApproximateQuantity,
    DirectedQuantity,
    Direction,
    RightTriangleValue,
    Turn,
    recursive_fft,
    reference_dft,
)
from dubsar.numbers import Rational, parse_number
from dubsar.semantic import SemanticAnalyzer
from dubsar.units import (
    DIMENSIONLESS,
    UNIT_TABLE,
    Quantity,
    lookup_unit,
    to_quantity,
)
from dubsar.values import DeterminationValue, EmptySentinel


class ReturnSignal(Exception):
    """Internal control-flow signal for procedure return."""

    def __init__(self, values: List[Any]) -> None:
        self.values = values


class Environment:
    """Environment mapping variable names to values."""

    def __init__(self, parent: Optional[Environment] = None, name: str = "tablet") -> None:
        self.parent = parent
        self.name = name
        self.bindings: Dict[str, Any] = {}

    def get(self, name: str) -> Any:
        if name in self.bindings:
            return self.bindings[name]
        if self.parent:
            return self.parent.get(name)
        raise DubSarNameError(f"Undefined quantity or variable: '{name}'")

    def set(self, name: str, value: Any) -> None:
        # If already bound in current environment, update it
        self.bindings[name] = value

    def update(self, name: str, value: Any) -> None:
        if name in self.bindings:
            self.bindings[name] = value
        elif self.parent and self.parent.has(name):
            self.parent.update(name, value)
        else:
            self.bindings[name] = value

    def has(self, name: str) -> bool:
        if name in self.bindings:
            return True
        if self.parent:
            return self.parent.has(name)
        return False


class Interpreter:
    """Tree-walking reference interpreter for DUB.SAR 1.0 tablets."""

    def __init__(
        self,
        input_fn: Optional[Callable[[str], str]] = None,
        output_fn: Optional[Callable[[str], None]] = None,
        source_file: Optional[str] = None,
        format_mode: str = "canonical",
        archive: Optional[TabletArchive] = None,
        archive_path: Optional[str] = None,
    ) -> None:
        self.source_file = source_file
        self.format_mode = format_mode
        self.input_fn = input_fn if input_fn is not None else input
        self.output_fn = output_fn if output_fn is not None else print
        self.outputs: List[str] = []
        self.procedures: Dict[str, Procedure] = {}
        self.global_env = Environment(name="tablet")
        self.current_env = self.global_env
        self.working_tablets: Dict[str, WorkingTablet] = {}
        self.consulted_tablets: Dict[str, TabletVersionInfo] = {}

        if archive is not None:
            self.archive = archive
        elif archive_path:
            self.archive = SQLiteTabletArchive(archive_path)
        elif source_file:
            from pathlib import Path
            sp = Path(source_file).resolve()
            db_file = sp.parent / f"{sp.stem}.tablets.db"
            self.archive = SQLiteTabletArchive(str(db_file))
        else:
            self.archive = SQLiteTabletArchive(":memory:")

    def run(self, program: Program) -> List[str]:
        """Executes a DUB.SAR tablet per Section 20."""
        # 1. Initialize standard library
        # 2. Semantic validation pass
        analyzer = SemanticAnalyzer(source_file=self.source_file)
        analyzer.analyze(program)

        # 3. Register all procedures
        for proc in program.procedures:
            self.procedures[proc.name] = proc

        # 4. Execute problem section in source order
        self.current_env = self.global_env
        for stmt in program.problem.body:
            self._exec_statement(stmt)

        # 5. Execute result section
        for stmt in program.result.body:
            self._exec_statement(stmt)

        # 6. Terminate with final observable output
        return self.outputs

    def _write_output(self, text: str) -> None:
        self.outputs.append(text)
        self.output_fn(text)

    def _resolve_tablet(self, expr: Any) -> Any:
        if isinstance(expr, Identifier):
            name = expr.name
            if self.current_env.has(name):
                val = self.current_env.get(name)
                if isinstance(val, (WorkingTablet, TabletVersionInfo, TabletReference)):
                    return val
            if name in self.working_tablets:
                return self.working_tablets[name]
            if name in self.consulted_tablets:
                return self.consulted_tablets[name]
            try:
                info = self.archive.consult(name)
                self.consulted_tablets[name] = info
                return info
            except Exception:
                raise DubSarTabletNotFoundError(f"Tablet '{name}' not found in archive", line=expr.line, col=expr.col)
        elif isinstance(expr, StringLiteral):
            name = expr.value
            if name in self.working_tablets:
                return self.working_tablets[name]
            if name in self.consulted_tablets:
                return self.consulted_tablets[name]
            try:
                info = self.archive.consult(name)
                self.consulted_tablets[name] = info
                return info
            except Exception:
                raise DubSarTabletNotFoundError(f"Tablet '{name}' not found in archive", line=expr.line, col=expr.col)
        elif isinstance(expr, (WorkingTablet, TabletVersionInfo, TabletReference)):
            return expr
        elif isinstance(expr, str):
            if expr in self.working_tablets:
                return self.working_tablets[expr]
            if expr in self.consulted_tablets:
                return self.consulted_tablets[expr]
            try:
                info = self.archive.consult(expr)
                self.consulted_tablets[expr] = info
                return info
            except Exception:
                raise DubSarTabletNotFoundError(f"Tablet '{expr}' not found in archive")
        else:
            val = self._eval_expression(expr)
            if isinstance(val, (WorkingTablet, TabletVersionInfo, TabletReference)):
                return val
            if isinstance(val, str):
                return self._resolve_tablet(val)
            raise DubSarInvalidTabletError(f"Invalid tablet expression: {val}", line=getattr(expr, "line", 0), col=getattr(expr, "col", 0))

    def _resolve_working_tablet(self, name: Any, line: int = 0, col: int = 0) -> WorkingTablet:
        if isinstance(name, WorkingTablet):
            return name
        if isinstance(name, (TabletVersionInfo, TabletReference)):
            raise DubSarImmutableTabletError(f"Cannot mutate persistent tablet '{getattr(name, 'name', name)}' (§57)", line=line, col=col)
        if isinstance(name, str):
            if name in self.working_tablets:
                return self.working_tablets[name]
            if name in self.consulted_tablets:
                raise DubSarImmutableTabletError(f"Cannot mutate persistent tablet '{name}' (§57)", line=line, col=col)
            if self.current_env.has(name):
                val = self.current_env.get(name)
                if isinstance(val, (TabletVersionInfo, TabletReference)):
                    raise DubSarImmutableTabletError(f"Cannot mutate persistent tablet '{name}' (§57)", line=line, col=col)
                if isinstance(val, WorkingTablet):
                    return val
            try:
                _ = self.archive.consult(name)
                raise DubSarImmutableTabletError(f"Cannot mutate persistent tablet '{name}' (§57)", line=line, col=col)
            except DubSarImmutableTabletError:
                raise
            except Exception:
                pass
            raise DubSarInvalidTabletError(f"Working tablet '{name}' not found", line=line, col=col)
        raise DubSarInvalidTabletError(f"Object {name!r} is not a working tablet", line=line, col=col)

    def _eval_take_entry(self, tablet_expr: Any, key_val: Any, line: int = 0, col: int = 0) -> Any:
        tab = self._resolve_tablet(tablet_expr)
        if isinstance(tab, (WorkingTablet, TabletVersionInfo)):
            res = tab.get(key_val)
            if res is None:
                raise DubSarEntryNotFoundError(f"Entry {key_val!r} not found in tablet '{tab.name}'", line=line, col=col)
            return res
        elif isinstance(tab, TabletReference):
            info = self.archive.consult(tab.name, version=tab.version)
            res = info.get(key_val)
            if res is None:
                raise DubSarEntryNotFoundError(f"Entry {key_val!r} not found in tablet '{tab.name}'", line=line, col=col)
            return res
        raise DubSarInvalidTabletError(f"Object {tab!r} is not a valid tablet", line=line, col=col)

    def _eval_seek_entry(self, tablet_expr: Any, target_val: Any, mode: str = "nearest", line: int = 0, col: int = 0) -> Any:
        tab = self._resolve_tablet(tablet_expr)
        entry = None
        if isinstance(tab, (WorkingTablet, TabletVersionInfo)):
            if mode == "first":
                entry = tab.first()
            elif mode == "last":
                entry = tab.last()
            else:
                entry = tab.seek_nearest(target_val)
            if entry is None:
                raise DubSarEntryNotFoundError(f"No entry found in tablet '{tab.name}' for {mode}", line=line, col=col)
            return entry[1]
        elif isinstance(tab, TabletReference):
            info = self.archive.consult(tab.name, version=tab.version)
            if mode == "first":
                entry = info.first()
            elif mode == "last":
                entry = info.last()
            else:
                entry = info.seek_nearest(target_val)
            if entry is None:
                raise DubSarEntryNotFoundError(f"No entry found in tablet '{tab.name}' for {mode}", line=line, col=col)
            return entry[1]
        raise DubSarInvalidTabletError(f"Object {tab!r} is not a valid tablet", line=line, col=col)

    # ==========================================================================
    # Statement execution
    # ==========================================================================

    def _exec_statement(self, stmt: Statement) -> None:
        if isinstance(stmt, Declaration):
            val = self._eval_expression(stmt.value)
            # If explicit unit is provided on declaration
            if stmt.unit is not None:
                u = lookup_unit(stmt.unit)
                if isinstance(val, Quantity):
                    val = Quantity(val.value, u)
                else:
                    val = Quantity(val, u)
            elif isinstance(val, (int, float, Rational)):
                val = Quantity(val, DIMENSIONLESS)
            self.current_env.update(stmt.name, val)

        elif isinstance(stmt, Determination):
            vals = {}
            for fname in stmt.fields:
                if self.current_env.has(fname):
                    vals[fname] = self.current_env.get(fname)
                else:
                    vals[fname] = DeterminationValue({}, is_empty=True)
            self.current_env.update(stmt.name, DeterminationValue(vals))

        elif isinstance(stmt, RetainStatement):
            cand_val = self.current_env.get(stmt.candidate) if self.current_env.has(stmt.candidate) else DeterminationValue({}, is_empty=True)
            target_val = self.current_env.get(stmt.target) if self.current_env.has(stmt.target) else DeterminationValue({}, is_empty=True)
            cond_val = self._eval_expression(stmt.condition)
            is_target_empty = (
                target_val is None
                or isinstance(target_val, EmptySentinel)
                or (isinstance(target_val, DeterminationValue) and target_val.is_empty)
            )
            if bool(cond_val) or is_target_empty:
                if isinstance(cand_val, DeterminationValue):
                    self.current_env.update(stmt.target, cand_val.clone())
                else:
                    self.current_env.update(stmt.target, cand_val)

        elif isinstance(stmt, Assignment):
            val = self._eval_expression(stmt.value)
            if len(stmt.targets) == 1:
                target = stmt.targets[0]
                # If RHS is a 1-element tuple, unwrap it
                if isinstance(val, (list, tuple)) and len(val) == 1:
                    val = val[0]
                self.current_env.update(target, val)
            else:
                # Tuple unpacking
                if not isinstance(val, (list, tuple)):
                    raise DubSarReturnError(
                        f"Expected {len(stmt.targets)} values to unpack, got single value",
                        line=stmt.line,
                        col=stmt.col,
                        source_file=self.source_file,
                    )
                if len(val) != len(stmt.targets):
                    raise DubSarReturnError(
                        f"Target unpack count mismatch: expected {len(stmt.targets)} values, got {len(val)}",
                        line=stmt.line,
                        col=stmt.col,
                        source_file=self.source_file,
                    )
                for target, item in zip(stmt.targets, val):
                    self.current_env.update(target, item)

        elif isinstance(stmt, Conditional):
            cond_val = self._eval_expression(stmt.condition)
            # Control flow truthiness
            is_true = bool(cond_val)
            if is_true:
                for s in stmt.body:
                    self._exec_statement(s)
            elif stmt.alternative:
                for s in stmt.alternative:
                    self._exec_statement(s)

        elif isinstance(stmt, Repetition):
            # Evaluate bounds
            if stmt.start is not None:
                start_q = to_quantity(self._eval_expression(stmt.start))
                if not start_q.value.is_integer:
                    raise DubSarRangeError(
                        f"Repetition range start must be an integer, got {start_q.value}",
                        line=stmt.line,
                        col=stmt.col,
                        source_file=self.source_file,
                    )
                start_val = int(start_q.value.numerator)
            else:
                start_val = 1

            end_q = to_quantity(self._eval_expression(stmt.end))
            if not end_q.value.is_integer:
                raise DubSarRangeError(
                    f"Repetition range upper bound must be an integer, got {end_q.value}",
                    line=stmt.line,
                    col=stmt.col,
                    source_file=self.source_file,
                )
            end_val = int(end_q.value.numerator)

            if end_val < 0:
                raise DubSarRangeError(
                    f"Repetition upper bound cannot be negative: {end_val}",
                    line=stmt.line,
                    col=stmt.col,
                    source_file=self.source_file,
                )

            # Execute bounded repetition (inclusive of upper bound per §12)
            loop_env = Environment(parent=self.current_env, name="repetition")
            old_env = self.current_env
            self.current_env = loop_env

            try:
                for idx in range(start_val, end_val + 1):
                    self.current_env.set(stmt.target, Quantity(idx, DIMENSIONLESS))
                    for s in stmt.body:
                        self._exec_statement(s)
            finally:
                self.current_env = old_env

        elif isinstance(stmt, ReturnStatement):
            evaled_values = [self._eval_expression(v) for v in stmt.values]
            raise ReturnSignal(evaled_values)

        elif isinstance(stmt, OutputStatement):
            val = self._eval_expression(stmt.value)
            if isinstance(val, DeterminationValue):
                for line in val.format_lines(format_mode=self.format_mode):
                    self._write_output(line)
            else:
                if isinstance(val, EmptySentinel):
                    out_str = "empty"
                elif isinstance(val, bool):
                    out_str = "1" if val else "0"
                elif isinstance(val, str):
                    out_str = val
                elif isinstance(val, (WorkingTablet, TabletVersionInfo)):
                    out_str = f'tablet "{val.name}" v{getattr(val, "version", 1)}'
                elif isinstance(val, list) and all(isinstance(x, TabletVersionInfo) for x in val):
                    out_str = "\n".join(f'version {v.version}: checksum={v.checksum[:8]} created_by={v.created_by}' for v in val)
                elif isinstance(val, Quantity):
                    out_str = val.format(format_mode=self.format_mode)
                elif isinstance(val, Rational):
                    out_str = val.format_canonical()
                else:
                    out_str = str(val)
                self._write_output(out_str)

        elif isinstance(stmt, ExpressionStatement):
            self._eval_expression(stmt.expr)

        elif isinstance(stmt, ConsultTablet):
            if isinstance(stmt.tablet_name, Identifier):
                name_str = stmt.tablet_name.name
            else:
                name_val = self._eval_expression(stmt.tablet_name)
                name_str = name_val.name if isinstance(name_val, (TabletVersionInfo, WorkingTablet)) else str(name_val)
            v_num = None
            if stmt.version:
                v_val = self._eval_expression(stmt.version)
                v_num = int(to_quantity(v_val).value.numerator)
            info = self.archive.consult(name_str, version=v_num)
            alias = stmt.alias or name_str
            self.consulted_tablets[alias] = info
            self.current_env.update(alias, info)

        elif isinstance(stmt, CreateWorkingTablet):
            shape = TabletShape(stmt.shape) if stmt.shape in ("table", "scalar", "sequence", "structured", "text") else TabletShape.TABLE
            wt = self.archive.create_working(stmt.name, shape=shape)
            if stmt.length is not None:
                wt.shape = TabletShape.SEQUENCE
                length_val = self._eval_expression(stmt.length)
                count = to_quantity(length_val).value.numerator if isinstance(length_val, Quantity) else int(length_val)
                for i in range(int(count)):
                    wt[Rational(i)] = Rational(0)
            self.working_tablets[stmt.name] = wt
            self.current_env.update(stmt.name, wt)
            if stmt.fields:
                wt.shape = TabletShape.STRUCTURED
                for f in stmt.fields:
                    if isinstance(f, Declaration):
                        f_val = self._eval_expression(f.value)
                        wt.put(f.name, f_val)
                    elif isinstance(f, Assignment):
                        f_val = self._eval_expression(f.value)
                        wt.put(f.targets[0], f_val)
                    else:
                        self._exec_statement(f)

        elif isinstance(stmt, AppendEntry):
            wt = self._resolve_working_tablet(stmt.working_name, line=stmt.line, col=stmt.col)
            val = self._eval_expression(stmt.value)
            wt.append(val)

        elif isinstance(stmt, IterateEntries):
            tab = self._resolve_tablet(stmt.tablet)
            entries_list: List[Tuple[Any, Any]] = []
            if isinstance(tab, (WorkingTablet, TabletVersionInfo)):
                entries_list = tab.items()
            elif isinstance(tab, TabletReference):
                info = self.archive.consult(tab.name, version=tab.version)
                entries_list = info.items()
            elif hasattr(tab, "entries"):
                if isinstance(tab.entries, dict):
                    entries_list = list(tab.entries.items())
                elif isinstance(tab.entries, list):
                    entries_list = list(tab.entries)

            loop_env = Environment(parent=self.current_env, name="iterate_entries")
            old_env = self.current_env
            self.current_env = loop_env
            try:
                for k, v in entries_list:
                    if stmt.key_target:
                        k_val = Quantity(k, DIMENSIONLESS) if isinstance(k, (int, Rational)) else k
                        self.current_env.update(stmt.key_target, k_val)
                    self.current_env.update(stmt.value_target, v)
                    if stmt.value_target == "entry":
                        self.current_env.update("v", v)
                    for s in stmt.body:
                        self._exec_statement(s)
            finally:
                self.current_env = old_env

        elif isinstance(stmt, CopyTablet):
            if stmt.source:
                src_val = self._eval_expression(stmt.source)
                src_name = str(src_val)
            else:
                if not self.consulted_tablets:
                    raise DubSarConsultationError("No consulted tablet available to copy", line=stmt.line, col=stmt.col)
                src_name = list(self.consulted_tablets.values())[-1].name
            v_num = None
            if stmt.version:
                v_val = self._eval_expression(stmt.version)
                v_num = int(to_quantity(v_val).value.numerator)
            wt = self.archive.copy(src_name, target_name=stmt.target, version=v_num)
            self.working_tablets[stmt.target] = wt
            self.current_env.update(stmt.target, wt)

        elif isinstance(stmt, DeriveTablet):
            if stmt.source:
                src_val = self._eval_expression(stmt.source)
                src_name = str(src_val)
            else:
                if not self.consulted_tablets:
                    raise DubSarConsultationError("No consulted tablet available to derive from", line=stmt.line, col=stmt.col)
                src_name = list(self.consulted_tablets.values())[-1].name
            v_num = None
            if stmt.version:
                v_val = self._eval_expression(stmt.version)
                v_num = int(to_quantity(v_val).value.numerator)
            wt = self.archive.derive(src_name, target_name=stmt.target, version=v_num)
            self.working_tablets[stmt.target] = wt
            self.current_env.update(stmt.target, wt)

        elif isinstance(stmt, PutEntry):
            wt = self._resolve_working_tablet(stmt.working_name, line=stmt.line, col=stmt.col)
            v = self._eval_expression(stmt.value)
            if stmt.key is not None:
                k = self._eval_expression(stmt.key)
                wt.put(k, v)
            else:
                if isinstance(v, DeterminationValue):
                    for f_k, f_v in v.fields.items():
                        wt.put(f_k, f_v)
                elif isinstance(v, dict):
                    for f_k, f_v in v.items():
                        wt.put(f_k, f_v)
                else:
                    wt.put(getattr(stmt.value, "name", "value"), v)

        elif isinstance(stmt, ReplaceEntry):
            wt = self._resolve_working_tablet(stmt.working_name, line=stmt.line, col=stmt.col)
            k = self._eval_expression(stmt.key)
            v = self._eval_expression(stmt.value)
            wt.replace(k, v)

        elif isinstance(stmt, RemoveEntry):
            wt = self._resolve_working_tablet(stmt.working_name, line=stmt.line, col=stmt.col)
            k = self._eval_expression(stmt.key)
            wt.remove(k)

        elif isinstance(stmt, InscribeTablet):
            wt = self._resolve_working_tablet(stmt.working_name, line=stmt.line, col=stmt.col)
            if isinstance(stmt.target_name, Identifier):
                target_name = stmt.target_name.name
            else:
                target_val = self._eval_expression(stmt.target_name)
                target_name = target_val.name if isinstance(target_val, (WorkingTablet, TabletVersionInfo)) else str(target_val)
            new_info = self.archive.inscribe(wt, target_name=target_name)
            self.consulted_tablets[target_name] = new_info
            self.current_env.update(target_name, new_info)

    # ==========================================================================
    # Expression evaluation
    # ==========================================================================

    def _eval_expression(self, expr: Expression) -> Any:
        if isinstance(expr, NumberLiteral):
            u = lookup_unit(expr.unit) if expr.unit else DIMENSIONLESS
            return Quantity(expr.value, u)

        elif isinstance(expr, StringLiteral):
            return expr.value

        elif isinstance(expr, InputExpr):
            prompt = expr.prompt
            raw_input = self.input_fn(prompt).strip()
            try:
                # Check if input string has trailing unit (e.g. "365.2422 𒌓" or "365.2422 day")
                parts = raw_input.split()
                if len(parts) >= 2:
                    num_part = parts[0]
                    unit_part = " ".join(parts[1:])
                    rat = parse_number(num_part)
                    u = lookup_unit(unit_part)
                    return Quantity(rat, u)

                # Single part: check if prompt specifies unit (e.g. "in days", "in 𒌓")
                rat = parse_number(raw_input)
                unit_to_use = DIMENSIONLESS
                prompt_lower = prompt.lower()
                if "in days" in prompt_lower or "in day" in prompt_lower or "in 𒌓" in prompt:
                    unit_to_use = lookup_unit("day")
                elif "in hours" in prompt_lower or "in hour" in prompt_lower:
                    unit_to_use = lookup_unit("hour")
                elif "in minutes" in prompt_lower or "in minute" in prompt_lower:
                    unit_to_use = lookup_unit("minute")
                elif "in seconds" in prompt_lower or "in second" in prompt_lower:
                    unit_to_use = lookup_unit("second")
                elif "in months" in prompt_lower or "in month" in prompt_lower or "in 𒌗" in prompt:
                    unit_to_use = lookup_unit("month")
                elif "in years" in prompt_lower or "in year" in prompt_lower or "in 𒈬" in prompt:
                    unit_to_use = lookup_unit("year")

                return Quantity(rat, unit_to_use)
            except Exception as e:
                raise DubSarInputError(
                    f"Invalid numeric input '{raw_input}': {e}",
                    line=expr.line,
                    col=expr.col,
                    source_file=self.source_file,
                )

        elif isinstance(expr, Identifier):
            # Check variable bindings
            if self.current_env.has(expr.name):
                return self.current_env.get(expr.name)
            if expr.name in self.working_tablets:
                return self.working_tablets[expr.name]
            if expr.name in self.consulted_tablets:
                return self.consulted_tablets[expr.name]
            try:
                info = self.archive.consult(expr.name)
                self.consulted_tablets[expr.name] = info
                return info
            except Exception:
                pass
            if expr.name in UNIT_TABLE:
                return Quantity(1, UNIT_TABLE[expr.name])
            raise DubSarNameError(
                f"Undefined quantity or variable: '{expr.name}'",
                line=expr.line,
                col=expr.col,
                source_file=self.source_file,
            )

        elif isinstance(expr, CallExpr):
            return self._eval_call(expr)

        elif isinstance(expr, UnaryOp):
            operand_val = self._eval_expression(expr.operand)
            if expr.op in ("-", "ta", "𒋫"):
                return -to_quantity(operand_val)
            elif expr.op in ("not", "nu", "𒉡"):
                return not bool(operand_val)
            raise DubSarSyntaxError(f"Unknown unary operator: {expr.op}", line=expr.line, col=expr.col)

        elif isinstance(expr, BinaryOp):
            left_val = self._eval_expression(expr.left)
            right_val = self._eval_expression(expr.right)
            return self._eval_binary(expr.op, left_val, right_val, expr.line, expr.col)

        elif isinstance(expr, EmptyLiteral):
            return EmptySentinel()

        elif isinstance(expr, FieldAccess):
            rec_val = self._eval_expression(expr.record)
            if isinstance(rec_val, DeterminationValue):
                return rec_val.get(expr.field)
            elif hasattr(rec_val, expr.field):
                return getattr(rec_val, expr.field)
            elif isinstance(rec_val, EmptySentinel):
                return EmptySentinel()
            raise DubSarNameError(f"Cannot access field '{expr.field}' on non-determination value: {rec_val}")

        elif isinstance(expr, PostfixExpr):
            stack: List[Any] = []
            for step in expr.steps:
                if isinstance(step, str):
                    op = step.lower()
                    if op in ("floor", "gur", "𒄥", "гур"):
                        v = to_quantity(stack.pop())
                        stack.append(v.floor())
                    elif op in ("ceil", "nim", "𒉏"):
                        v = to_quantity(stack.pop())
                        stack.append(v.ceil())
                    elif op in ("nearest", "round", "ri", "𒊑"):
                        # In postfix form, a tablet and target mean nearest-entry lookup.
                        if len(stack) >= 2 and isinstance(
                            stack[-2], (WorkingTablet, TabletVersionInfo, TabletReference)
                        ):
                            target_val = stack.pop()
                            tablet = stack.pop()
                            stack.append(
                                self._eval_seek_entry(
                                    tablet, target_val, mode="nearest", line=expr.line, col=expr.col
                                )
                            )
                        else:
                            v = to_quantity(stack.pop())
                            stack.append(v.nearest())
                    elif op in ("absolute", "abs", "te", "𒋼"):
                        v = to_quantity(stack.pop())
                        stack.append(v.abs())
                    elif op in ("add", "zi", "𒍣", "+"):
                        b = to_quantity(stack.pop())
                        a = to_quantity(stack.pop())
                        stack.append(a + b)
                    elif op in ("subtract", "sub", "ta", "𒋫", "-"):
                        b = to_quantity(stack.pop())
                        a = to_quantity(stack.pop())
                        stack.append(a - b)
                    elif op in ("multiply", "mul", "sha", "ša", "𒊭", "*"):
                        b = to_quantity(stack.pop())
                        a = to_quantity(stack.pop())
                        stack.append(a * b)
                    elif op in ("divide", "div", "ni", "𒉌", "/"):
                        b = to_quantity(stack.pop())
                        a = to_quantity(stack.pop())
                        stack.append(a / b)
                    elif op in ("modulo", "%"):
                        b = to_quantity(stack.pop())
                        a = to_quantity(stack.pop())
                        stack.append(a % b)
                    elif op in ("power", "^", "**"):
                        b = to_quantity(stack.pop())
                        a = to_quantity(stack.pop())
                        stack.append(a ** int(b.value.numerator))
                    elif op in ("lesser", "tur", "𒌉", "<"):
                        b = stack.pop()
                        a = stack.pop()
                        stack.append(self._eval_lesser(a, b))
                    elif op in ("greater", "gal", "𒃲", ">"):
                        b = stack.pop()
                        a = stack.pop()
                        stack.append(self._eval_greater(a, b))
                    elif op in ("equal", "sa", "sá", "𒊓", "=="):
                        b = stack.pop()
                        a = stack.pop()
                        stack.append(a == b)
                    elif op in ("take", "shu", "šu", "𒋗"):
                        b = stack.pop()  # key
                        a = stack.pop()  # tablet
                        stack.append(self._eval_take_entry(a, b, expr.line, expr.col))
                    elif op in ("put", "gar", "𒃻"):
                        val = stack.pop()
                        k = stack.pop()
                        tab = stack.pop()
                        wt = self._resolve_tablet(tab)
                        if isinstance(wt, (TabletVersionInfo, TabletReference)):
                            raise DubSarImmutableTabletError(f"Cannot put into persistent tablet '{getattr(wt, 'name', wt)}' (§57)", line=expr.line, col=expr.col)
                        if not isinstance(wt, WorkingTablet):
                            raise DubSarInvalidTabletError(f"'{tab}' is not a working tablet", line=expr.line, col=expr.col)
                        wt.put(k, val)
                    elif op in ("append", "dah", "tah", "𒈭"):
                        val = stack.pop()
                        tab = stack.pop()
                        wt = self._resolve_tablet(tab)
                        if isinstance(wt, (TabletVersionInfo, TabletReference)):
                            raise DubSarImmutableTabletError(f"Cannot append to persistent tablet '{getattr(wt, 'name', wt)}' (§57)", line=expr.line, col=expr.col)
                        if not isinstance(wt, WorkingTablet):
                            raise DubSarInvalidTabletError(f"'{tab}' is not a working tablet", line=expr.line, col=expr.col)
                        next_k = wt.append(val)
                        stack.append(Quantity(next_k, DIMENSIONLESS))
                    elif op in ("length", "gid", "gíd", "us", "uš", "𒁍", "𒍑"):
                        tab = stack.pop()
                        tab_obj = self._resolve_tablet(tab)
                        if hasattr(tab_obj, "length"):
                            ln = tab_obj.length()
                        elif hasattr(tab_obj, "entries"):
                            ln = len(tab_obj.entries)
                        else:
                            ln = len(tab_obj)
                        stack.append(Quantity(Rational(ln), DIMENSIONLESS))
                    elif op in ("remove", "delete"):
                        k = stack.pop()
                        tab = stack.pop()
                        wt = self._resolve_tablet(tab)
                        if isinstance(wt, (TabletVersionInfo, TabletReference)):
                            raise DubSarImmutableTabletError(f"Cannot remove entry from persistent tablet '{getattr(wt, 'name', wt)}' (§57)", line=expr.line, col=expr.col)
                        if not isinstance(wt, WorkingTablet):
                            raise DubSarInvalidTabletError(f"'{tab}' is not a working tablet", line=expr.line, col=expr.col)
                        wt.remove(k)
                    elif op == "first":
                        tab = stack.pop()
                        stack.append(self._eval_seek_entry(tab, None, mode="first", line=expr.line, col=expr.col))
                    elif op == "last":
                        tab = stack.pop()
                        stack.append(self._eval_seek_entry(tab, None, mode="last", line=expr.line, col=expr.col))
                    elif op == "square":
                        v = to_quantity(stack.pop())
                        stack.append(v.square())
                    elif op == "square-root":
                        v = to_quantity(stack.pop())
                        stack.append(v.square_root(allow_approx=False))
                    elif op == "right-triangle":
                        b = stack.pop()
                        a = stack.pop()
                        stack.append(RightTriangleValue.determine(short_side=a, long_side=b))
                    elif op in ("validate-triangle", "validate_triangle"):
                        tri = stack.pop()
                        if hasattr(tri, "is_valid"):
                            stack.append(tri.is_valid())
                        else:
                            stack.append(False)
                    elif op in ("inclination", "feed", "mūṣû", "musu", "kussû", "kussu"):
                        run = to_quantity(stack.pop())
                        rise = to_quantity(stack.pop())
                        if op in ("feed", "mūṣû", "musu"):
                            stack.append(run / rise)
                        else:
                            from dubsar.geometry import make_inclination
                            stack.append(make_inclination(rise=rise, run=run))
                    elif op == "direction":
                        v = stack.pop()
                        if isinstance(v, Turn):
                            stack.append(Direction(v))
                        else:
                            stack.append(Direction.from_components(x=1, y=0).rotate(v))
                    elif op in ("turn", "whole-turn", "half-turn", "quarter-turn", "eighth-turn"):
                        if op == "whole-turn":
                            stack.append(Turn.whole())
                        elif op == "half-turn":
                            stack.append(Turn.half())
                        elif op == "quarter-turn":
                            stack.append(Turn.quarter())
                        elif op == "eighth-turn":
                            stack.append(Turn.eighth())
                        else:
                            frac = stack.pop()
                            stack.append(Turn(frac))
                    elif op == "rotate":
                        turn_val = stack.pop()
                        target = stack.pop()
                        if hasattr(target, "rotate"):
                            stack.append(target.rotate(turn_val))
                        elif isinstance(target, (Quantity, Rational, int)):
                            dq = DirectedQuantity(target)
                            stack.append(dq.rotate(turn_val))
                        else:
                            raise DubSarTypeError(f"Cannot rotate target of type {type(target)}")
                    elif op == "approximate":
                        val = stack.pop()
                        stack.append(ApproximateQuantity(val, precision=6))
                    elif op in ("dft", "inverse-dft", "idft"):
                        tab = stack.pop()
                        tab_obj = self._resolve_tablet(tab)
                        stack.append(reference_dft(tab_obj, inverse=(op in ("inverse-dft", "idft"))))
                    elif op in ("fft", "inverse-fft", "ifft"):
                        tab = stack.pop()
                        tab_obj = self._resolve_tablet(tab)
                        stack.append(recursive_fft(tab_obj, inverse=(op in ("inverse-fft", "ifft"))))
                    else:
                        raise DubSarSyntaxError(f"Unknown postfix operation: {op}")
                elif isinstance(step, ApplyRecipe):
                    rec_name = step.recipe
                    if rec_name in self.procedures:
                        proc = self.procedures[rec_name]
                        num_params = len(proc.parameters)
                        args = [stack.pop() for _ in range(num_params)]
                        args.reverse()
                        res = self._call_procedure(proc, args)
                        stack.append(res)
                    elif rec_name in BUILTINS:
                        func = BUILTINS[rec_name]
                        import inspect
                        sig = inspect.signature(func)
                        num_params = len(sig.parameters)
                        args = [stack.pop() for _ in range(num_params)]
                        args.reverse()
                        stack.append(func(*args))
                    else:
                        raise DubSarNameError(f"Undefined recipe: '{rec_name}'", line=step.line, col=step.col)
                elif isinstance(step, Expression):
                    stack.append(self._eval_expression(step))
                else:
                    stack.append(step)
            return stack[-1] if stack else None

        elif isinstance(expr, CompareExpr):
            left_val = self._eval_expression(expr.left)
            right_val = self._eval_expression(expr.right) if expr.right else None
            rel = getattr(expr, "relation", getattr(expr, "op", "lesser"))
            if rel in ("lesser", "tur", "𒌉", "<"):
                return self._eval_lesser(left_val, right_val)
            elif rel in ("greater", "gal", "𒃲", ">"):
                return self._eval_greater(left_val, right_val)
            elif rel in ("equal", "sa", "sá", "𒊓", "=="):
                return left_val == right_val
            elif rel in ("not-equal", "!="):
                return left_val != right_val
            else:
                return self._eval_binary(rel, left_val, right_val, expr.line, expr.col)

        elif isinstance(expr, IsExpr):
            target_val = self._eval_expression(expr.target)
            if expr.predicate in ("empty", "nu", "none", "𒉡"):
                if isinstance(target_val, EmptySentinel):
                    return True
                if isinstance(target_val, DeterminationValue):
                    return target_val.is_empty
                return False
            elif expr.predicate in ("not-empty", "!empty"):
                if isinstance(target_val, EmptySentinel):
                    return False
                if isinstance(target_val, DeterminationValue):
                    return not target_val.is_empty
                return True
            raise DubSarSyntaxError(f"Unknown predicate: {expr.predicate}")

        elif isinstance(expr, TupleExpr):
            return [self._eval_expression(e) for e in expr.elements]

        elif isinstance(expr, ApplyRecipe):
            call_expr = CallExpr(callee=expr.recipe, arguments=expr.arguments, line=expr.line, col=expr.col)
            return self._eval_call(call_expr)

        elif isinstance(expr, TakeEntry):
            key_val = self._eval_expression(expr.key)
            return self._eval_take_entry(expr.tablet, key_val, expr.line, expr.col)

        elif isinstance(expr, SeekEntry):
            target_val = self._eval_expression(expr.target) if expr.target is not None else None
            return self._eval_seek_entry(expr.tablet, target_val, expr.mode, expr.line, expr.col)

        elif isinstance(expr, TabletHistory):
            tab = self._resolve_tablet(expr.tablet)
            name = getattr(tab, "name", str(tab))
            return self.archive.history(name)

        elif isinstance(expr, SequenceLength):
            tab = self._resolve_tablet(expr.tablet)
            if hasattr(tab, "length"):
                ln = tab.length()
            elif hasattr(tab, "entries"):
                ln = len(tab.entries)
            else:
                ln = len(tab)
            return Quantity(Rational(ln), DIMENSIONLESS)

        raise DubSarSyntaxError(f"Cannot evaluate expression: {expr}", line=expr.line, col=expr.col)

    def _eval_lesser(self, a: Any, b: Any) -> bool:
        if isinstance(b, EmptySentinel):
            return True
        if isinstance(a, EmptySentinel):
            return False
        if isinstance(a, DeterminationValue) or isinstance(b, DeterminationValue):
            return False
        return to_quantity(a) < to_quantity(b)

    def _eval_greater(self, a: Any, b: Any) -> bool:
        if isinstance(b, EmptySentinel):
            return False
        if isinstance(a, EmptySentinel):
            return True
        if isinstance(a, DeterminationValue) or isinstance(b, DeterminationValue):
            return False
        return to_quantity(a) > to_quantity(b)

    def _eval_call(self, call: CallExpr) -> Any:
        # Check builtins first
        if call.callee in BUILTINS:
            func = BUILTINS[call.callee]
            evaled_args = [self._eval_expression(a) for a in call.arguments]
            try:
                return func(*evaled_args)
            except DubSarError:
                raise
            except Exception as e:
                raise DubSarUnitError(
                    f"Error in builtin '{call.callee}': {e}",
                    line=call.line,
                    col=call.col,
                    source_file=self.source_file,
                )

        # Check declared procedures
        if call.callee in self.procedures:
            proc = self.procedures[call.callee]
            evaled_args = [self._eval_expression(a) for a in call.arguments]
            return self._call_procedure(proc, evaled_args)

        raise DubSarNameError(
            f"Call to undefined procedure: '{call.callee}'",
            line=call.line,
            col=call.col,
            source_file=self.source_file,
        )

    def _call_procedure(self, proc: Procedure, evaled_args: List[Any]) -> Any:
        if len(evaled_args) != len(proc.parameters):
            raise DubSarReturnError(
                f"Procedure '{proc.name}' takes {len(proc.parameters)} arguments, got {len(evaled_args)}",
                line=proc.line,
                col=proc.col,
                source_file=self.source_file,
            )

        # Bind to new procedure environment
        proc_env = Environment(parent=self.global_env, name=f"proc:{proc.name}")
        for param_name, arg_val in zip(proc.parameters, evaled_args):
            proc_env.set(param_name, arg_val)

        old_env = self.current_env
        self.current_env = proc_env

        try:
            for stmt in proc.body:
                self._exec_statement(stmt)
            raise DubSarReturnError(
                f"Procedure '{proc.name}' reached end without returning a result",
                line=proc.line,
                col=proc.col,
                source_file=self.source_file,
            )
        except ReturnSignal as ret:
            ret_vals = ret.values
            if len(ret_vals) == 1:
                return ret_vals[0]
            return ret_vals
        finally:
            self.current_env = old_env

    def _eval_binary(self, op: str, left: Any, right: Any, line: int, col: int) -> Any:
        # Comparison operators
        if op in ("==", "!=", "<", "<=", ">", ">="):
            if isinstance(left, EmptySentinel) or isinstance(right, EmptySentinel):
                if op == "<":
                    return self._eval_lesser(left, right)
                elif op == "<=":
                    return isinstance(right, EmptySentinel) or left == right
                elif op == ">":
                    return self._eval_greater(left, right)
                elif op == ">=":
                    return isinstance(left, EmptySentinel) or left == right
                elif op == "==":
                    return isinstance(left, EmptySentinel) and isinstance(right, EmptySentinel)
                elif op == "!=":
                    return not (isinstance(left, EmptySentinel) and isinstance(right, EmptySentinel))
            ql = to_quantity(left)
            qr = to_quantity(right)
            if op == "==":
                return ql == qr
            elif op == "!=":
                return ql != qr
            elif op == "<":
                return ql < qr
            elif op == "<=":
                return ql <= qr
            elif op == ">":
                return ql > qr
            elif op == ">=":
                return ql >= qr

        # Arithmetic operators
        ql = to_quantity(left)
        qr = to_quantity(right)

        if op in ("+", "zi", "add", "𒍣"):
            return ql + qr
        elif op in ("-", "ta", "sub", "𒋫"):
            return ql - qr
        elif op in ("*", "ša", "sha", "mul", "𒊭"):
            return ql * qr
        elif op in ("/", "ni", "div", "𒉌"):
            return ql / qr
        elif op == "%":
            return ql % qr
        elif op == "**":
            if not qr.value.is_integer:
                raise DubSarUnitError(
                    f"Power exponent must be an integer, got {qr.value}",
                    line=line,
                    col=col,
                    source_file=self.source_file,
                )
            return ql ** int(qr.value.numerator)

        raise DubSarSyntaxError(f"Unknown binary operator: {op}", line=line, col=col)
