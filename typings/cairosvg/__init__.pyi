"""CairoSVG's PNG byte conversion, the only API used by the optional asset script.

This overload is for an in-memory conversion without a write_to destination.
"""
def svg2png(
    *, bytestring: bytes | str, output_width: int | None = None,
    output_height: int | None = None, background_color: str | None = None,
) -> bytes: ...
