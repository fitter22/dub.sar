# WebAssembly Compilation

DUB.SAR can compile the supported language subset to WebAssembly Text (`.wat`), which can be assembled into standard binary `.wasm` modules using standard toolchains such as `wat2wasm`. Generated modules embed rational arithmetic helpers and import host functions for output.

---

## Architecture

- **Stack Operations**: Maps DUB.SAR stack expressions directly to Wasm value stack operations.
- **Embedded Rational Arithmetic**: Emits internal Wasm functions for bounded 64-bit integer rational addition, subtraction, multiplication, division, comparison, and GCD reduction. Intermediate calculations use exact 128-bit arithmetic and cross-reduction; values that cannot fit in signed 64-bit bounds trap with `unreachable` instead of wrapping. Rational literals outside signed 64-bit bounds are rejected at compile time with `DubSarWasmCompileError`.
- **Host Interface**: Generated modules import `dubsar_print_str`, `dubsar_print_int`, `dubsar_print_rat`, and `dubsar_input_rat` from the host environment. The input import is reserved but unused by the currently supported subset.

## Supported Language Subset

The WebAssembly backend currently lowers:

- Dimensionless rational declarations, assignments, and output.
- Addition, subtraction, multiplication, division, unary negation, floor, ceiling, nearest, absolute value, and exact square root.
- Numeric comparisons in conditionals, bounded repetitions, and numeric procedures.
- Direct text-literal output.

Remainder, exponentiation, units, input expressions, empty sentinels, determination records, retention, tablets and archive access, geometry, and Fourier operations are not implemented by this target. Only the operations listed above are lowered; other expressions and verbs are rejected with a source-located `DubSarWasmCompileError`. Unsupported programs do not produce partial or stack-invalid WebAssembly.

---

## Compiling to WebAssembly Text

```bash
dubsar compile tablet.dub -o tablet.wat --target=wasm

# Assemble into binary .wasm using WABT wat2wasm:
wat2wasm tablet.wat -o tablet.wasm
```
