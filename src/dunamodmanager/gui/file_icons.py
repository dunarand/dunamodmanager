"""Map common staged-file extensions to bundled icon names."""

from dunamodmanager.gui import symbolic_icons as icons


def get_file_icon_name(filename: str) -> str:
    """Return a symbolic icon for the file's type."""
    _, separator, extension = filename.lower().rpartition(".")
    if not separator:
        return icons.FILE

    if extension in ("zip", "7z", "rar", "tar", "gz", "archive", "pak", "ba2", "bsa", "bik"):
        return icons.ARCHIVE
    if extension in ("lua", "py"):
        return icons.SCRIPT_FILE
    if extension in ("reds", "js", "ts", "cs", "cpp", "c", "h", "hpp", "rs"):
        return icons.SOURCE_FILE
    if extension in ("json", "yaml", "yml", "toml"):
        return icons.STRUCTURED_FILE
    if extension in ("xml", "html", "htm"):
        return icons.MARKUP_FILE
    if extension in ("ini", "cfg", "conf", "config"):
        return icons.SETTINGS_FILE
    if extension in ("dll", "exe", "so", "bin", "asi", "dylib"):
        return icons.BINARY_FILE
    if extension in ("png", "jpg", "jpeg", "dds", "tga", "bmp", "gif", "webp", "svg"):
        return icons.IMAGE
    if extension in ("wav", "mp3", "ogg", "flac", "wem", "bnk", "opus"):
        return icons.AUDIO
    if extension in ("txt", "md", "pdf", "rtf", "doc", "docx", "log"):
        return icons.TEXT_DOCUMENT
    return icons.FILE
