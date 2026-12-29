import os
import re
import sys
import json
import logging
import subprocess
from datetime import datetime
import pytz
from feedgen.feed import FeedGenerator
from github import Github

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

def load_json(filepath, default_value):
    if not os.path.exists(filepath):
        return default_value
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        logging.error(f"Error loading {filepath}: {e}")
        return default_value

def save_json(filepath, data):
    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

# yt-dlp runs apart from this script: its own interpreter if YTDLP_PYTHON is set, no config file
# from the current folder, and without the GitHub token in its environment.
def ytdlp_cmd():
    return [os.environ.get('YTDLP_PYTHON') or sys.executable, '-I', '-m', 'yt_dlp', '--ignore-config']

def ytdlp_env():
    return {k: v for k, v in os.environ.items() if not k.startswith(('GITHUB_', 'GIT_'))}

def get_client_args():
    cookies = os.environ.get('YTDLP_COOKIES_FILE', '')
    if cookies and os.path.exists(cookies):
        return ['--cookies', cookies]
    return ['--extractor-args', 'youtube:player_client=android']

def get_playlist_videos(playlist_url):
    logging.info(f"Fetching playlist info from: {playlist_url}")
    cmd = ytdlp_cmd() + get_client_args() + ['--flat-playlist', '--dump-json', '--', playlist_url]
    result = subprocess.run(cmd, capture_output=True, text=True, env=ytdlp_env())
    if result.returncode != 0:
        logging.error(f"yt-dlp error: {result.stderr}")
        return []
    
    videos = []
    for line in result.stdout.strip().split('\n'):
        if line:
            videos.append(json.loads(line))
    return videos

def get_video_details(video_url):
    logging.info(f"Fetching details for {video_url}")
    cmd = ytdlp_cmd() + get_client_args() + ['--dump-json', '--', video_url]
    result = subprocess.run(cmd, capture_output=True, text=True, env=ytdlp_env())
    if result.returncode != 0:
        logging.error(f"Error fetching details: {result.stderr}")
        # Scheduled or private: not public yet, so not a failure. The next run looks again.
        if any(w in result.stderr for w in ('Video unavailable', 'Private video', 'Premieres in')):
            return False
        return None
    return json.loads(result.stdout)

def download_audio(video_url, output_filename):
    logging.info(f"Downloading audio for {video_url}...")
    ffmpeg = os.environ.get('FFMPEG_LOCATION', '')
    cmd = ytdlp_cmd() + get_client_args() + (['--ffmpeg-location', ffmpeg] if ffmpeg else []) + [
        '-x', '--audio-format', 'mp3',
        '--audio-quality', '4',
        '-o', output_filename,
        '--', video_url
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, env=ytdlp_env())
    if result.returncode != 0:
        logging.error(f"Error downloading {video_url}: {result.stderr}")
        return False
    return True

def upload_to_github_release(github_token, repo_name, tag_name, file_path):
    g = Github(github_token)
    repo = g.get_repo(repo_name)
    
    # Ensure release exists
    try:
        release = repo.get_release(tag_name)
    except:
        logging.info(f"Creating release {tag_name}")
        release = repo.create_git_release(tag=tag_name, name=f"Episode {tag_name}", message="Automated podcast release")
    
    logging.info(f"Uploading {file_path} to release {tag_name}...")
    try:
        asset = release.upload_asset(file_path)
        return asset.browser_download_url
    except Exception as e:
        # Asset might already exist
        logging.warning(f"Failed to upload (might already exist): {e}")
        for asset in release.get_assets():
            if asset.name == os.path.basename(file_path):
                return asset.browser_download_url
    return None

def generate_rss(config, episodes, output_file):
    fg = FeedGenerator()
    fg.load_extension('podcast')
    
    fg.title(config['podcast_title'])
    fg.description(config['podcast_description'])
    github_repo = os.environ.get('GITHUB_REPOSITORY', 'username/repo')
    username = github_repo.split('/')[0]
    repo = github_repo.split('/')[1] if '/' in github_repo else 'repo'
    pages_url = f"https://{username}.github.io/{repo}/"

    # The repo can change owner (YeshivaPod moved to the site's organization, 11/2026).
    # Cover and audio URLs saved under an earlier owner are written with the current
    # one, so the feed doesn't lean on GitHub's redirect from the old address.
    def current_owner(url):
        url = re.sub(r'^https://[^/]+\.github\.io/' + re.escape(repo) + '/', pages_url, url)
        return re.sub(r'^https://github\.com/[^/]+/' + re.escape(repo) + '/',
                      f'https://github.com/{github_repo}/', url)

    cover_url = current_owner(config['podcast_cover_image_url'])

    fg.author({'name': config['podcast_author'], 'email': config['podcast_email']})
    fg.logo(cover_url)
    fg.subtitle(config['podcast_description'])
    fg.language('he') # Hebrew by default
    fg.link(href=pages_url, rel='alternate')
    
    fg.podcast.itunes_category('Education')
    fg.podcast.itunes_image(cover_url)
    fg.podcast.itunes_explicit('no')
    fg.podcast.itunes_author(config['podcast_author'])
    fg.podcast.itunes_owner(name=config['podcast_author'], email=config['podcast_email'])

    # Add episodes in reverse chronological order (newest first)
    # Ensure episodes is sorted by upload_date descending, or just iterate reversed if we append newest at the end
    # Actually, FeedGenerator handles ordering, but we can just add them.
    for ep in episodes:
        fe = fg.add_entry()
        fe.id(ep['id'])
        fe.title(ep['title'])
        fe.description(ep['description'] or ep['title'])
        
        # Parse yt-dlp upload_date (YYYYMMDD) to datetime
        upload_date = datetime.strptime(ep['upload_date'], '%Y%m%d')
        # Make timezone aware (UTC)
        upload_date = upload_date.replace(tzinfo=pytz.UTC)
        fe.published(upload_date)
        
        # Podtrac Prefix for analytics
        audio_url_for_rss = current_owner(ep['audio_url'])
        if audio_url_for_rss.startswith('https://'):
            audio_url_for_rss = 'https://dts.podtrac.com/redirect.mp3/' + audio_url_for_rss[8:]
        
        # Enclosure
        fe.enclosure(audio_url_for_rss, str(ep.get('file_size', 0)), 'audio/mpeg')

        # iTunes item image
        if ep.get('thumbnail'):
            fe.podcast.itunes_image(ep['thumbnail'])
    
    fg.rss_file(output_file, pretty=True)
    logging.info(f"RSS feed saved to {output_file}")

def main():
    config = load_json('podcast_info.json', {})
    if not config:
        logging.error("podcast_info.json not found or invalid.")
        return
        
    episodes = load_json('episodes.json', [])
    processed_ids = {ep['id'] for ep in episodes}
    # An audio-only episode (add_audio_episode.py) may later get a video in the
    # playlist. Its YouTube ID is listed under 'aliases' so it isn't added twice.
    processed_ids |= {a for ep in episodes for a in ep.get('aliases', [])}
    
    github_token = os.environ.get('GITHUB_TOKEN')
    github_repo = os.environ.get('GITHUB_REPOSITORY')
    
    if not github_token or not github_repo:
        logging.warning("GITHUB_TOKEN or GITHUB_REPOSITORY not set. Audio upload to releases will be skipped.")
    
    if not config['youtube_playlist_url'].startswith('https://www.youtube.com/'):
        sys.exit('youtube_playlist_url is not a YouTube address')
    videos = get_playlist_videos(config['youtube_playlist_url'])
    if not videos:
        logging.error('The playlist could not be read.')
        sys.exit(4 if os.environ.get('PODCAST_STRICT') else 0)
    videos.reverse() # Process oldest to newest (assuming newest-first playlist)
    new_episodes_found = False
    episodes_added = 0
    failed = 0
    MAX_BATCH_SIZE = 2
    
    for video in videos:
        if episodes_added >= MAX_BATCH_SIZE:
            logging.info(f"Reached batch limit of {MAX_BATCH_SIZE} episodes. Stopping for now.")
            break
        vid = video['id']
        if vid in processed_ids:
            continue
            
        logging.info(f"New video found: {video.get('title', vid)}")
        details = get_video_details(f"https://www.youtube.com/watch?v={vid}")
        if not details:
            failed += details is None
            continue
            
        mp3_filename = f"{vid}.mp3"
        success = download_audio(details['webpage_url'], mp3_filename)
        
        if not success:
            failed += 1
        else:
            file_size = os.path.getsize(mp3_filename)
            audio_url = ""
            
            if github_token and github_repo:
                # A git tag cannot start with "-", and YouTube IDs sometimes do.
                tag_name = f"ep{vid}" if vid.startswith("-") else vid
                audio_url = upload_to_github_release(github_token, github_repo, tag_name, mp3_filename)
                
            if audio_url:
                ep_data = {
                    'id': vid,
                    'title': details.get('title', 'Unknown Title'),
                    'description': f"לצפייה בסרטון המקורי ביוטיוב: https://www.youtube.com/watch?v={vid}\n\n" + details.get('description', ''),
                    'upload_date': datetime.utcnow().strftime('%Y%m%d'),
                    'duration': details.get('duration', 0),
                    'audio_url': audio_url,
                    'file_size': file_size,
                    'thumbnail': f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                }
                episodes.append(ep_data)
                save_json('episodes.json', episodes)
                processed_ids.add(vid)
                new_episodes_found = True
                episodes_added += 1
                
                # Cleanup mp3 locally after upload
                os.remove(mp3_filename)
            else:
                failed += 1
                logging.error("Failed to get audio URL from GitHub releases. Not saving to episodes.json.")
        
    if new_episodes_found or not os.path.exists('rss.xml'):
        generate_rss(config, episodes, 'rss.xml')
    else:
        logging.info("No new episodes to process.")
    # New videos that could not be added are a failure, not "nothing new" (26/11-28/12/2026 went unnoticed).
    if failed and not episodes_added:
        logging.error(f"{failed} new video(s) found, none could be added.")
        sys.exit(3 if os.environ.get('PODCAST_STRICT') else 0)

if __name__ == '__main__':
    main()
