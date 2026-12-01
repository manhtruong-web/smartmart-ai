"""Tìm kiếm ảnh tương tự trực tiếp từ SQL Server.

Đã thay thế hoàn toàn cơ chế lấy ảnh từ dataset bên ngoài / GitHub.
Dữ liệu ảnh và vector embedding được lưu trữ và truy xuất từ SQL Server.
"""

from .image_service import ImageIndex, ProductImageSearchEngine

__all__ = ["ImageIndex", "ProductImageSearchEngine"]
