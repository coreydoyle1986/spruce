ALTER TABLE subtitle_folder_reports ADD COLUMN target TEXT NOT NULL DEFAULT '';
ALTER TABLE subtitle_folder_reports ADD COLUMN files_json TEXT NOT NULL DEFAULT '[]';
