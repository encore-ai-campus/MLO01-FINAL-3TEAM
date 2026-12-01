"""Retain the XLSM entry point for existing import scripts."""
from openpyxl.xml.constants import XLSM as MAIN

from .parse_excel import parse_excel

__all__ = ["MAIN", "parse_xlsm"]


def parse_xlsm(archive, content):
    return parse_excel(archive, content, "xlsm")
