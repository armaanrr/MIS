import logging
import os
import subprocess
import sys

# Setup logging with proper single-line string formatting
logging.basicConfig(
    filename="mis_pipeline_execution.log",
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

# Console logger to see progress directly in PowerShell
console_handler = logging.StreamHandler()
console_handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
logging.getLogger().addHandler(console_handler)

# Order of runner execution
RUNNER_SCRIPTS = [
    "cms_mongodb_runner.py",     # MongoDB / CMS Script
    "citywise_runner.py",        # GA4 & Firebase
    "plan_399_899_runner.py", 
    "mux_engagement_runner.py",  # Mux Engagement & QoE (Watch Time, Rebuffer, Smoothness)
    "playstore_runner.py",
    "meta_ads_runner.py",
    "appstore_runner.py"        # Meta Ads Spend & Installs
]

def execute_daily_mis_pipeline():
    logging.info("==================================================")
    logging.info("Starting Daily MIS Automation Master Execution Pipeline...")
    logging.info("==================================================")
    
    failed_scripts = []

    for script in RUNNER_SCRIPTS:
        if not os.path.exists(script):
            logging.error(f"Script file not found: {script}. Skipping...")
            failed_scripts.append((script, "File not found"))
            continue

        try:
            logging.info(f"Triggering runner: {script}...")
            
            # sys.executable uses the exact Python environment running this orchestrator (Windows compatible)
            result = subprocess.run(
                [sys.executable, script],
                check=True,
                capture_output=True,
                text=True
            )
            
            if result.stdout:
                logging.info(f"Output from {script}:\n{result.stdout.strip()}")
            logging.info(f"SUCCESS: {script} finished execution.")

        except subprocess.CalledProcessError as err:
            error_msg = err.stderr.strip() if err.stderr else str(err)
            logging.error(f"FAILED: Execution error in {script}:\n{error_msg}")
            failed_scripts.append((script, error_msg))

    logging.info("==================================================")
    if failed_scripts:
        logging.warning("Master Pipeline completed WITH ERRORS.")
        for script, err in failed_scripts:
            logging.warning(f" - {script} failed: {err}")
    else:
        logging.info("Master Daily MIS Automation Pipeline Completed Successfully!")
    logging.info("==================================================")

if __name__ == "__main__":
    execute_daily_mis_pipeline()