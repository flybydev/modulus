# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Engineering calculators for agents that design electronics, so numbers are computed, not guessed.
Each result says which formula it used, so a design document can show its working.
"""
import ast
import math
import operator
from typing import Annotated

from modulus.core.resources.tool import function

_OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
              ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Mod: operator.mod}
_FUNCTIONS = {"sqrt": math.sqrt, "log": math.log, "log10": math.log10, "exp": math.exp, "sin": math.sin,
              "cos": math.cos, "tan": math.tan, "atan": math.atan, "abs": abs, "min": min, "max": max,
              "round": round, "ceil": math.ceil, "floor": math.floor}
_CONSTANTS = {"pi": math.pi, "e": math.e}
COPPER_MIL_PER_OZ = 1.378


def _evaluate(node):
    if isinstance(node, ast.Expression):
        return _evaluate(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
        return _OPERATORS[type(node.op)](_evaluate(node.left), _evaluate(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _OPERATORS:
        return _OPERATORS[type(node.op)](_evaluate(node.operand))
    if isinstance(node, ast.Name) and node.id in _CONSTANTS:
        return _CONSTANTS[node.id]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCTIONS and not node.keywords:
        return _FUNCTIONS[node.func.id](*[_evaluate(a) for a in node.args])
    raise ValueError("Use numbers, + - * / ** ( ), pi, and sqrt, log, log10, exp, sin, cos, tan, atan, abs, min, max, round, ceil, floor")


def _number(x: float) -> str:
    return f"{x:.4g}"


@function("Evaluate an arithmetic expression exactly, e.g. a power budget: 3.3*0.18 + 5*0.05")
def calculate(expression: Annotated[str, "Arithmetic, e.g. (5-3.3)*0.25 or sqrt(2)*50"]) -> str:
    try:
        result = _evaluate(ast.parse(expression.replace("^", "**"), mode="eval"))
    except SyntaxError:
        raise ValueError(f"Can't read {expression!r} as arithmetic") from None
    return f"{expression} = {_number(result)}"


@function("Power a linear regulator (LDO) dissipates, and its junction temperature if theta_ja is given")
def ldo_dissipation(vin: Annotated[float, "Input voltage, V"], vout: Annotated[float, "Output voltage, V"],
                    load_ma: Annotated[float, "Load current, mA"],
                    quiescent_ma: Annotated[float, "Regulator's own ground current, mA"] = 0.0,
                    theta_ja: Annotated[float, "Package thermal resistance, junction to ambient, degC/W (0 if unknown)"] = 0.0,
                    ambient_c: Annotated[float, "Ambient temperature, degC"] = 25.0) -> dict:
    if vin <= vout:
        raise ValueError(f"vin ({vin} V) must be above vout ({vout} V) for a linear regulator")
    watts = (vin - vout) * load_ma / 1000 + vin * quiescent_ma / 1000
    result = {"dissipation_mw": round(watts * 1000, 2), "efficiency_pct": round(100 * vout * load_ma / (vin * (load_ma + quiescent_ma)), 1),
              "formula": "P = (Vin - Vout) * Iload + Vin * Iq"}
    if theta_ja:
        result.update(junction_c=round(ambient_c + watts * theta_ja, 1), junction_formula="Tj = Ta + P * theta_ja")
    return result


@function("Junction (or case) temperature of a part from its power and thermal resistance")
def junction_temperature(power_mw: Annotated[float, "Power dissipated, mW"],
                         theta_c_per_w: Annotated[float, "Thermal resistance to ambient, degC/W"],
                         ambient_c: Annotated[float, "Ambient temperature, degC"]) -> dict:
    rise = power_mw / 1000 * theta_c_per_w
    return {"rise_c": round(rise, 2), "temperature_c": round(ambient_c + rise, 2), "formula": "T = Ta + P * theta"}


@function("Minimum PCB trace width for a current (IPC-2221 charts)")
def trace_width(current_a: Annotated[float, "Current, A"],
                temp_rise_c: Annotated[float, "Allowed temperature rise, degC (10 is usual)"] = 10.0,
                copper_oz: Annotated[float, "Copper weight, oz/ft^2 (1 oz = 35 um)"] = 1.0,
                external: Annotated[bool, "Outer layer (true) or inner layer (false)"] = True) -> dict:
    k = 0.048 if external else 0.024
    area_mil2 = (current_a / (k * temp_rise_c ** 0.44)) ** (1 / 0.725)
    width_mil = area_mil2 / (copper_oz * COPPER_MIL_PER_OZ)
    return {"width_mil": round(width_mil, 2), "width_mm": round(width_mil * 0.0254, 3),
            "formula": f"IPC-2221: I = {k} * dT^0.44 * A^0.725, A in mil^2, {copper_oz} oz copper",
            "layer": "external" if external else "internal"}


def _microstrip_z0(width_mm, height_mm, er, thickness_mm):
    return 87 / math.sqrt(er + 1.41) * math.log(5.98 * height_mm / (0.8 * width_mm + thickness_mm))


@function("Characteristic impedance of a surface microstrip (IPC-2141A, about +/-5%; confirm with a field solver)")
def microstrip_impedance(width_mm: Annotated[float, "Trace width, mm"],
                         height_mm: Annotated[float, "Dielectric height to the reference plane, mm"],
                         er: Annotated[float, "Dielectric constant (FR-4 about 4.2-4.5 at 1.5 GHz)"] = 4.3,
                         thickness_mm: Annotated[float, "Copper thickness, mm (1 oz = 0.035)"] = 0.035) -> dict:
    z0 = _microstrip_z0(width_mm, height_mm, er, thickness_mm)
    ratio = width_mm / height_mm
    return {"z0_ohm": round(z0, 1), "w_over_h": round(ratio, 2),
            "formula": "IPC-2141A: Z0 = 87/sqrt(er+1.41) * ln(5.98h / (0.8w + t))",
            "valid": 0.1 < ratio < 2.0 and er < 15}


@function("Surface microstrip width for a target impedance (IPC-2141A, about +/-5%; confirm with a field solver)")
def microstrip_width(z0_ohm: Annotated[float, "Target impedance, Ohm (50 for GNSS RF)"],
                     height_mm: Annotated[float, "Dielectric height to the reference plane, mm"],
                     er: Annotated[float, "Dielectric constant (FR-4 about 4.2-4.5 at 1.5 GHz)"] = 4.3,
                     thickness_mm: Annotated[float, "Copper thickness, mm (1 oz = 0.035)"] = 0.035) -> dict:
    low, high = 0.01, 20 * height_mm
    for _ in range(80):
        mid = (low + high) / 2
        if _microstrip_z0(mid, height_mm, er, thickness_mm) > z0_ohm:
            low = mid
        else:
            high = mid
    width = (low + high) / 2
    return {"width_mm": round(width, 3), "width_mil": round(width / 0.0254, 1),
            "check_z0_ohm": round(_microstrip_z0(width, height_mm, er, thickness_mm), 1),
            "formula": "IPC-2141A, solved for w", "valid": 0.1 < width / height_mm < 2.0}


@function("Resistor that sets an LED's current, and the power it dissipates")
def led_resistor(supply_v: Annotated[float, "Supply or GPIO voltage, V"], forward_v: Annotated[float, "LED forward voltage, V"],
                 current_ma: Annotated[float, "LED current, mA"]) -> dict:
    if supply_v <= forward_v:
        raise ValueError("The supply must be above the LED's forward voltage")
    ohms = (supply_v - forward_v) / (current_ma / 1000)
    return {"resistor_ohm": round(ohms, 1), "power_mw": round((supply_v - forward_v) * current_ma, 2),
            "formula": "R = (Vs - Vf) / I"}


@function("Cut-off frequency of an RC low-pass filter, or the capacitor for a cut-off")
def rc_filter(resistor_ohm: Annotated[float, "Resistance, Ohm"],
              capacitor_nf: Annotated[float, "Capacitance, nF (0 to solve for it)"] = 0.0,
              cutoff_hz: Annotated[float, "Wanted cut-off, Hz (when solving for the capacitor)"] = 0.0) -> dict:
    if capacitor_nf:
        return {"cutoff_hz": round(1 / (2 * math.pi * resistor_ohm * capacitor_nf * 1e-9), 3), "formula": "f = 1/(2 pi R C)"}
    if cutoff_hz:
        return {"capacitor_nf": round(1e9 / (2 * math.pi * resistor_ohm * cutoff_hz), 4), "formula": "C = 1/(2 pi R f)"}
    raise ValueError("Give capacitor_nf, or cutoff_hz to solve for the capacitor")
