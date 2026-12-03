"""Construct a flawed proof and its diagnosis and repair in one model call."""
from .common import single, preview as _preview

name = "proof_repair"
description = "Diagnose and repair a documented flaw introduced into a usable argument."


def preview(source, context, params):
    return _preview(source, context, params, name)


def generate(source, context, params):
    return single(source, context, params, name)
