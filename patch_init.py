import re

filename = '/home/azureuser/antigravity/antigravity/quant_pipeline/run_dryrun_umm_tf2bp_24h.py'
with open(filename, 'r') as f:
    content = f.read()

setup_code = """        self.step_count = 0

        # LOG MANAGEMENT (Rotating File)
        self.log_handler = RotatingFileHandler(LOG_PATH, maxBytes=5*1024*1024, backupCount=3, encoding='utf-8')
        self.logger_fmt = logging.Formatter('[%(asctime)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
        self.log_handler.setFormatter(self.logger_fmt)
        self.app_logger = logging.getLogger("umm_tf2bp_dryrun")
        self.app_logger.setLevel(logging.INFO)
        if not self.app_logger.handlers:
            self.app_logger.addHandler(self.log_handler)
            
        # DATA LAKE PRODUCER (Execution Log)
        self.pq_logger = ParquetLogger(base_dir="data/parquet")"""

content = content.replace("        self.step_count = 0", setup_code)

with open(filename, 'w') as f:
    f.write(content)

filename_arena = '/home/azureuser/antigravity/antigravity/quant_pipeline/run_dryrun_approved_arena.py'
with open(filename_arena, 'r') as f:
    content = f.read()
content = content.replace("        self.step_count = 0", setup_code.replace("umm_tf2bp_dryrun", "arena_dryrun"))
with open(filename_arena, 'w') as f:
    f.write(content)

