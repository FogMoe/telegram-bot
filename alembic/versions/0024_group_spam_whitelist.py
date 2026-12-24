"""Per-group allowlist for the spam filter (/spam whitelist).

- group_spam_whitelist：每个（群, 用户）一行，行存在即表示这个成员在本群的白名单里，他发的消息不经过垃圾信息过滤
  （链接、@提及、垃圾词与 AI 识别）。`user_name` 是加入时的名字，只用来在 `/spam whitelist` 列表里显示，
  读不到时为 NULL；`added_by` 是执行操作的管理员。

新表，`CREATE TABLE IF NOT EXISTS` 即可重入。时间列由代码用数据库时钟（`UTC_TIMESTAMP(6)`）写入。
降级会丢弃白名单，仅用于开发环境。
"""

from alembic import op

revision = "0024_group_spam_whitelist"
down_revision = "0023_group_spam_ai"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE IF NOT EXISTS `group_spam_whitelist` (
  `chat_id` BIGINT NOT NULL,
  `user_id` BIGINT NOT NULL,
  `user_name` VARCHAR(255) NULL DEFAULT NULL,
  `added_by` BIGINT NOT NULL,
  `created_at` DATETIME(6) NOT NULL,
  PRIMARY KEY (`chat_id`, `user_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"""
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS `group_spam_whitelist`")
