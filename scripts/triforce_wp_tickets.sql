-- Run in the WordPress database after verifying the site prefix.
CREATE TABLE IF NOT EXISTS wp_triforce_tickets (
    ticket_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    uid BIGINT UNSIGNED NOT NULL,
    expires BIGINT UNSIGNED NOT NULL,
    INDEX (expires), INDEX (uid)
) ENGINE=InnoDB;
