# Start the GCP SSH SOCKS5 tunnel for the Groww broker.
# Run this from PowerShell (or cmd) in the repo root, then start the bot.
gcloud compute ssh groww-bot --zone=us-west1-a --tunnel-through-iap --ssh-flag="-D" --ssh-flag="1080" --ssh-flag="-N"
