from __future__ import annotations

import os
import shutil
from dataclasses import dataclass

from app.services.document_parser.support.filename_limits import (
    truncate_internal_filename,
)


@dataclass(frozen=True)
class StoredDocxAsset:
    absolute_path: str
    relative_path: str
    name: str
    extension: str


class DocxAssetStore:
    def __init__(self, output_dir: str) -> None:
        self.output_dir = output_dir
        self.image_dir = os.path.join(output_dir, "images")
        self.table_dir = os.path.join(output_dir, "tables")

    def reset(self) -> None:
        self._reset_dir(self.table_dir)
        self._reset_dir(self.image_dir)

    def write_image(self, name: str, extension: str, data: bytes) -> StoredDocxAsset:
        asset: StoredDocxAsset = self._build_asset(self.image_dir, name, extension)
        with open(asset.absolute_path, "wb") as image_file:
            image_file.write(data)
        return asset

    def rename_image(self, asset: StoredDocxAsset, new_name: str) -> StoredDocxAsset:
        renamed_asset: StoredDocxAsset = self._build_asset(
            self.image_dir, new_name, asset.extension
        )
        if asset.absolute_path != renamed_asset.absolute_path:
            os.rename(asset.absolute_path, renamed_asset.absolute_path)
        return renamed_asset

    def write_table(self, name: str, html: str) -> StoredDocxAsset:
        asset: StoredDocxAsset = self._build_asset(self.table_dir, name, ".html")
        with open(asset.absolute_path, "w", encoding="utf-8") as table_file:
            table_file.write(html)
        return asset

    @staticmethod
    def _build_asset(directory: str, name: str, extension: str) -> StoredDocxAsset:
        original_filename: str = f"{name}{extension}"
        filename: str = truncate_internal_filename(original_filename)
        stored_name: str = name
        stored_extension: str = extension
        if filename != original_filename:
            stored_name, stored_extension = os.path.splitext(filename)
        return StoredDocxAsset(
            absolute_path=os.path.join(directory, filename),
            relative_path=f"{os.path.basename(directory)}/{filename}",
            name=stored_name,
            extension=stored_extension,
        )

    @staticmethod
    def _reset_dir(directory: str) -> None:
        if os.path.isdir(directory):
            shutil.rmtree(directory)
        os.makedirs(directory, exist_ok=True)
