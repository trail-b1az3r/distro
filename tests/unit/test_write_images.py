"""Write's images: the Image button works, and JPEG XL goes through Qt's image plugin, so no libjxl is linked."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
WRITE = ROOT / "apps/write"
PKGBUILD = ROOT / "packages/pkgbuild/write/PKGBUILD.in"


def test_the_image_button_has_its_dialog():
    editor = (WRITE / "qml/Editor.qml").read_text(encoding="utf-8")
    assert "onClicked: imageDialog.open()" in editor
    assert "id: imageDialog" in editor  # it was referenced but never defined, so the button did nothing
    assert "import QtQuick.Dialogs" in editor
    assert "*.jxl" in editor
    assert "Files.importImage(source, Files.dirOf(root.path))" in editor


def test_jpeg_xl_is_decoded_by_qt_and_kept_as_png():
    files = (WRITE / "src/files.cpp").read_text(encoding="utf-8")
    assert 'QImageReader::supportedImageFormats().contains("jxl")' in files
    assert 'image.save(images + u\'/\' + name, "png")' in files
    assert "imageImportError" in (WRITE / "src/files.h").read_text(encoding="utf-8")


def test_write_never_links_libjxl():
    cmake = (WRITE / "CMakeLists.txt").read_text(encoding="utf-8")
    assert not re.search(r"jxl", cmake, re.I)
    pkg = PKGBUILD.read_text(encoding="utf-8")
    assert "'kimageformats: JPEG XL (.jxl) images'" in pkg
    assert "NEEDED.*libjxl" in pkg  # check() fails if a build ever links it


def test_import_image_mode_exists_for_the_check():
    main = (WRITE / "src/main.cpp").read_text(encoding="utf-8")
    assert '"--import-image"' in main
