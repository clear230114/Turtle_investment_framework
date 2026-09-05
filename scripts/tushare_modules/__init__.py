"""Turtle Investment Framework - tushare_modules package.

Re-exports the mixin classes that compose ``TushareClient``.

The package name is a holdover: the data source is now the 同花顺/fuyao REST API
(see ``scripts/fuyao/``), but every ``get_*`` section method in here is written
against the Tushare *column and unit* contract, which the fuyao adapters
reproduce. Renaming the package would rename the seam without changing it.
"""

from tushare_modules.infrastructure import InfrastructureMixin
from tushare_modules.financials import FinancialsMixin
from tushare_modules.other_data import OtherDataMixin
from tushare_modules.derived_metrics import DerivedMetricsMixin
from tushare_modules.assembly import AssemblyMixin, WarningsCollector

__all__ = [
    "InfrastructureMixin", "FinancialsMixin",
    "OtherDataMixin", "DerivedMetricsMixin", "AssemblyMixin",
    "WarningsCollector",
]
