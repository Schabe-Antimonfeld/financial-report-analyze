-- 管理端 · 审计表（003）
-- 用法：mysql -u root -p futures_reports < backend/database/003_admin_audit.sql
-- 依赖：先执行 001_raw.sql 与 002_analysis.sql。
--
-- 本迁移只新增表，不改动 001／002 的任何字段，可与 1 号维护的正式迁移并存。
-- 表缺失时管理端仍能工作，只是「操作日志」为空并在页面提示执行本脚本。

USE futures_reports;

CREATE TABLE IF NOT EXISTS admin_audit_log (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    action VARCHAR(64) NOT NULL,
    target_kind VARCHAR(32) NOT NULL,
    target_id BIGINT UNSIGNED NULL,
    reviewer VARCHAR(64) NOT NULL DEFAULT 'admin',
    before_json JSON NULL,
    after_json JSON NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY ix_audit_created (created_at, id),
    KEY ix_audit_target (target_kind, target_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
