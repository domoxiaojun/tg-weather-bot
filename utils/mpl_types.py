"""Narrow adapters for Matplotlib's untyped Artist **properties and font paths.

The bundled Matplotlib stubs leave these keyword dictionaries untyped. Keep
the supported entry points and their return values explicit here; all other
Matplotlib calls continue using the library's own declarations.
"""
from collections.abc import Callable, Sequence
from typing import BinaryIO, Protocol, cast

from matplotlib import font_manager
from matplotlib.artist import Artist
from matplotlib.axes import Axes
from matplotlib.collections import FillBetweenPolyCollection, PathCollection
from matplotlib.container import BarContainer
from matplotlib.figure import Figure
from matplotlib.font_manager import FontProperties
from matplotlib.legend import Legend
from matplotlib.lines import Line2D
from matplotlib.patches import Rectangle
from matplotlib.text import Annotation, Text
from matplotlib.ticker import FuncFormatter
from numpy.typing import ArrayLike


class FigureProperties(Protocol):
    def text(self, x: float, y: float, s: str, **properties: object) -> Text: ...
    def savefig(self, fname: BinaryIO, **properties: object) -> None: ...
    def add_axes(self, rect: Sequence[float], **properties: object) -> Axes: ...
    def legend(self, handles: Sequence[Artist], labels: Sequence[str], **properties: object) -> Legend: ...


class AxesProperties(Protocol):
    def text(self, x: float, y: float, s: str, **properties: object) -> Text: ...
    def annotate(self, text: str, xy: tuple[float, float], **properties: object) -> Annotation: ...
    def tick_params(self, **properties: object) -> None: ...
    def grid(self, visible: bool | None = None, **properties: object) -> None: ...
    def axvspan(self, xmin: float, xmax: float, **properties: object) -> Rectangle: ...
    def axvline(self, x: float = 0, **properties: object) -> Line2D: ...
    def axhline(self, y: float = 0, **properties: object) -> Line2D: ...
    def set_xticks(self, ticks: Sequence[float], **properties: object) -> list[object]: ...
    def set_yticks(self, ticks: Sequence[float], **properties: object) -> list[object]: ...
    def set_xticklabels(self, labels: Sequence[str], **properties: object) -> list[Text]: ...
    def set_xlabel(self, xlabel: str, **properties: object) -> Text: ...
    def set_ylabel(self, ylabel: str, **properties: object) -> Text: ...
    def fill_between(self, x: ArrayLike, y1: ArrayLike, y2: ArrayLike = 0, **properties: object) -> FillBetweenPolyCollection: ...
    def plot(self, *args: ArrayLike | str, **properties: object) -> list[Line2D]: ...
    def scatter(self, x: ArrayLike, y: ArrayLike, **properties: object) -> PathCollection: ...
    def bar(self, x: ArrayLike, height: ArrayLike, **properties: object) -> BarContainer: ...


def figure_api(figure: Figure) -> FigureProperties:
    return cast(FigureProperties, cast(object, figure))


def axes_api(axes: Axes) -> AxesProperties:
    return cast(AxesProperties, cast(object, axes))


def formatter(callback: Callable[[float, int | None], str]) -> FuncFormatter:
    return FuncFormatter(callback)


def add_font(path: str) -> None:
    add = cast(Callable[[str], None], getattr(font_manager.fontManager, "addfont"))
    add(path)


class FontLookup(Protocol):
    def __call__(self, prop: FontProperties, *, fallback_to_default: bool = True) -> str: ...


def font_file(properties: FontProperties, *, fallback_to_default: bool = True) -> str:
    lookup = cast(FontLookup, getattr(font_manager, "findfont"))
    return lookup(properties, fallback_to_default=fallback_to_default)
