"""Explicit rectangular board and four corner holes, all lengths in millimetres."""

from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class BoardConvention:
    width: float
    height: float
    layers: int
    diameter: float
    center_offset: float
    keepout_radius: float

    def __post_init__(self):
        lengths = (self.width, self.height, self.diameter, self.center_offset, self.keepout_radius)
        if (not all(type(n) in (int, float) and isfinite(n) and n > 0 for n in lengths)
                or self.layers not in (2, 4)
                or self.diameter / 2 >= min(self.center_offset, self.keepout_radius)
                or 2 * self.center_offset + self.diameter >= min(self.width, self.height)):
            raise ValueError("invalid_board_convention")

    @property
    def holes(self):
        d = self.center_offset
        return [[x, y, self.diameter] for x in (d, self.width - d) for y in (d, self.height - d)]

    @property
    def hole_gap(self):
        return self.keepout_radius - self.diameter / 2

    @property
    def supplement(self):
        centers = "、".join(f"({x:g}, {y:g})" for x, y, _ in self.holes)
        return (f"公开工程约定：板框尺寸按宽 W × 高 H 标注，W={self.width:g} mm，H={self.height:g} mm，"
                f"{self.layers} 层。以左下角为原点，X 向右，Y 向上。四角各设一个直径 {self.diameter:g} mm "
                f"的非金属化安装孔，孔心距相邻两条板边各 {self.center_offset:g} mm。"
                f"孔心坐标（mm）为 {centers}。每个孔心半径 {self.keepout_radius:g} mm 内禁止铜、过孔及元件。")
