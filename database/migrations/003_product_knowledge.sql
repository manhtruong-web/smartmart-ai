/*
    SmartMart AI - Product knowledge store

    Run this script in the existing SmartMartAI database after reviewing and
    backing up that database. It only creates/adds knowledge rows; it does not
    modify dbo.SanPham, prices, stock, images, or existing knowledge rows.
*/
SET NOCOUNT ON;
SET XACT_ABORT ON;

IF DB_NAME() <> N'SmartMartAI'
    THROW 51000, 'Run this migration in the SmartMartAI database.', 1;

IF OBJECT_ID(N'dbo.SanPham', N'U') IS NULL
    THROW 51001, 'Required table dbo.SanPham does not exist.', 1;

BEGIN TRY
    BEGIN TRANSACTION;

    IF OBJECT_ID(N'dbo.ChiTietSanPham', N'U') IS NULL
    BEGIN
        CREATE TABLE dbo.ChiTietSanPham
        (
            MaSP INT NOT NULL
                CONSTRAINT PK_ChiTietSanPham PRIMARY KEY,
            MoTaChiTiet NVARCHAR(MAX) NULL,
            ThanhPhan NVARCHAR(MAX) NULL,
            HuongVi NVARCHAR(1000) NULL,
            ThongTinDinhDuongJson NVARCHAR(MAX) NULL,
            CongDung NVARCHAR(MAX) NULL,
            DoiTuongSuDung NVARCHAR(MAX) NULL,
            HuongDanSuDung NVARCHAR(MAX) NULL,
            CachBaoQuan NVARCHAR(MAX) NULL,
            QuyCachDongGoi NVARCHAR(1000) NULL,
            NguonGoc NVARCHAR(1000) NULL,
            ThongTinHanSuDung NVARCHAR(1000) NULL,
            ThuocTinhDanhMucJson NVARCHAR(MAX) NULL,
            TruongDaXacMinhJson NVARCHAR(MAX) NOT NULL
                CONSTRAINT DF_ChiTietSanPham_TruongDaXacMinh
                DEFAULT (N'[]'),
            NguonDuLieuJson NVARCHAR(MAX) NOT NULL
                CONSTRAINT DF_ChiTietSanPham_NguonDuLieu
                DEFAULT (N'{}'),
            TrangThaiXacMinh VARCHAR(24) NOT NULL
                CONSTRAINT DF_ChiTietSanPham_TrangThai
                DEFAULT ('unverified'),
            NgayXacMinh DATETIME2(0) NULL,
            NgayCapNhat DATETIME2(0) NOT NULL
                CONSTRAINT DF_ChiTietSanPham_NgayCapNhat
                DEFAULT (SYSDATETIME()),
            CONSTRAINT FK_ChiTietSanPham_SanPham
                FOREIGN KEY (MaSP) REFERENCES dbo.SanPham(MaSP),
            CONSTRAINT CK_ChiTietSanPham_TrangThai
                CHECK (TrangThaiXacMinh IN
                    ('unverified', 'partially_verified', 'verified', 'rejected')),
            CONSTRAINT CK_ChiTietSanPham_Json
                CHECK (
                    ISJSON(TruongDaXacMinhJson) = 1
                    AND ISJSON(NguonDuLieuJson) = 1
                    AND (ThongTinDinhDuongJson IS NULL OR ISJSON(ThongTinDinhDuongJson) = 1)
                    AND (ThuocTinhDanhMucJson IS NULL OR ISJSON(ThuocTinhDanhMucJson) = 1)
                )
        );
    END
    ELSE IF COL_LENGTH(N'dbo.ChiTietSanPham', N'MaSP') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'MoTaChiTiet') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'ThanhPhan') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'HuongVi') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'ThongTinDinhDuongJson') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'CongDung') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'DoiTuongSuDung') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'HuongDanSuDung') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'CachBaoQuan') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'QuyCachDongGoi') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'NguonGoc') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'ThongTinHanSuDung') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'ThuocTinhDanhMucJson') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'TruongDaXacMinhJson') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'NguonDuLieuJson') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'TrangThaiXacMinh') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'NgayXacMinh') IS NULL
         OR COL_LENGTH(N'dbo.ChiTietSanPham', N'NgayCapNhat') IS NULL
    BEGIN
        THROW 51002, 'dbo.ChiTietSanPham exists with an incompatible schema; inspect it before migration.', 1;
    END;

    INSERT INTO dbo.ChiTietSanPham
    (
        MaSP,
        MoTaChiTiet,
        TruongDaXacMinhJson,
        NguonDuLieuJson,
        TrangThaiXacMinh
    )
    SELECT
        sp.MaSP,
        NULLIF(LTRIM(RTRIM(sp.MoTa)), N''),
        CASE
            WHEN NULLIF(LTRIM(RTRIM(sp.MoTa)), N'') IS NULL THEN N'[]'
            ELSE N'["detailed_description"]'
        END,
        CASE
            WHEN NULLIF(LTRIM(RTRIM(sp.MoTa)), N'') IS NULL THEN N'{}'
            ELSE N'{"detailed_description":{"ten_nguon":"SQL Server dbo.SanPham.MoTa","tham_chieu":"dbo.SanPham.MoTa"}}'
        END,
        CASE
            WHEN NULLIF(LTRIM(RTRIM(sp.MoTa)), N'') IS NULL THEN 'unverified'
            ELSE 'partially_verified'
        END
    FROM dbo.SanPham AS sp
    WHERE NOT EXISTS
    (
        SELECT 1
        FROM dbo.ChiTietSanPham AS detail
        WHERE detail.MaSP = sp.MaSP
    );

    IF OBJECT_ID(N'dbo.AI_MigrationHistory', N'U') IS NOT NULL
       AND NOT EXISTS
       (
           SELECT 1
           FROM dbo.AI_MigrationHistory
           WHERE Version = N'003_Product_Knowledge'
       )
    BEGIN
        INSERT INTO dbo.AI_MigrationHistory (Version, Description)
        VALUES
        (
            N'003_Product_Knowledge',
            N'Add sourced, verifiable product-specific knowledge storage'
        );
    END;

    COMMIT TRANSACTION;
END TRY
BEGIN CATCH
    IF @@TRANCOUNT > 0
        ROLLBACK TRANSACTION;
    THROW;
END CATCH;

SELECT
    COUNT_BIG(*) AS ProductKnowledgeRows,
    SUM(CASE WHEN TrangThaiXacMinh = 'verified' THEN 1 ELSE 0 END) AS VerifiedProducts,
    SUM(CASE WHEN TrangThaiXacMinh = 'partially_verified' THEN 1 ELSE 0 END) AS PartiallyVerifiedProducts,
    SUM(CASE WHEN TrangThaiXacMinh = 'unverified' THEN 1 ELSE 0 END) AS UnverifiedProducts
FROM dbo.ChiTietSanPham;
