-- Mounted only on the first boot of the isolated Compose lab volume.
REVOKE ALL PRIVILEGES, GRANT OPTION FROM 'ai_task_lab'@'%';
GRANT SELECT, INSERT, UPDATE ON `ai\_task\_platform`.* TO 'ai_task_lab'@'%';
