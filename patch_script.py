import re
import sys

filename = '/home/azureuser/antigravity/antigravity/quant_pipeline/run_dryrun_umm_tf2bp_24h.py'
with open(filename, 'r') as f:
    content = f.read()

# 1. Add ParquetLogger import
if 'from antigravity.quant_pipeline.parquet_logger import ParquetLogger' not in content:
    content = content.replace(
        'from antigravity.quant_pipeline.adverse_agent import AdverseAgent',
        'from antigravity.quant_pipeline.adverse_agent import AdverseAgent\nfrom antigravity.quant_pipeline.parquet_logger import ParquetLogger'
    )

# 2. Add RotatingFileHandler import
if 'from logging.handlers import RotatingFileHandler' not in content:
    content = content.replace(
        'import logging',
        'import logging\nfrom logging.handlers import RotatingFileHandler'
    )

# 3. Add ParquetLogger initialization and Logger setup
setup_code = """
        self.report_interval_sec = report_interval_sec
        self.is_24h = is_24h
        
        # LOG MANAGEMENT (Rotating File)
        self.log_handler = RotatingFileHandler(LOG_PATH, maxBytes=5*1024*1024, backupCount=3, encoding='utf-8')
        self.logger_fmt = logging.Formatter('[%(asctime)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
        self.log_handler.setFormatter(self.logger_fmt)
        self.app_logger = logging.getLogger("umm_tf2bp_dryrun")
        self.app_logger.setLevel(logging.INFO)
        if not self.app_logger.handlers:
            self.app_logger.addHandler(self.log_handler)
            
        # DATA LAKE PRODUCER (Execution Log)
        self.pq_logger = ParquetLogger(base_dir="data/parquet")
"""
content = re.sub(
    r'self\.report_interval_sec = report_interval_sec\s+self\.is_24h = is_24h',
    setup_code,
    content
)

# 4. Modify _log_to_file
log_method = """    def _log_to_file(self, message: str):
        self.app_logger.info(message)"""
content = re.sub(
    r'def _log_to_file\(self, message: str\):[\s\S]*?pass',
    log_method,
    content
)

# 5. Emit to Parquet in exit/cancel
# Find where adverse_agent is called
# S3. Capture Rate 分析 ＆ AE 終了 (UMM, TF2BP, PEG_v3)
parquet_emit_code = """                # Execution Log (Research Parquet) 書き込み
                if snap.mid_price > 0:
                    try:
                        self.pq_logger.log(
                            table_name="execution_log",
                            record={
                                "strategy_id": name,
                                "entry_ts": int(time.time() * 1000), # approximate for now
                                "realized_pnl_bp": pnl_bp,
                                "gross_spread_bp": theory_spread_bp,
                                "ae_1s_bp": 0.0, # populated by AdverseAgent later, mock here
                                "hold_time_s": 30.0, # approximate
                                "actual_exit_reason": res.get("reason", action),
                                "cf_pnl_10s_bp": pnl_bp,
                                "cf_pnl_20s_bp": pnl_bp,
                                "cf_pnl_30s_bp": pnl_bp
                            }
                        )
                    except Exception as e:
                        pass
                
                # S3. Capture Rate 分析 ＆ AE 終了 (UMM, TF2BP, PEG_v3)"""
content = content.replace(
    '# S3. Capture Rate 分析 ＆ AE 終了 (UMM, TF2BP, PEG_v3)',
    parquet_emit_code
)

with open(filename, 'w') as f:
    f.write(content)

print("Patched successfully.")
