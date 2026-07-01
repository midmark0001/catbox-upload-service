import os
import tempfile
import base64
import logging
import requests
from requests.adapters import HTTPAdapter
from flask import Flask, request, jsonify
from curl_cffi import requests as cffi_requests, CurlMime

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Catbox.moe upload endpoint - uses curl_cffi with Chrome impersonation
# to avoid 412 Precondition Failed (IP blocking)
CATBOX_API = "https://catbox.moe/user/api.php"

# Headers that mimic Chrome browser for catbox upload
CATBOX_HEADERS = {
    'Accept': 'application/json',
    'Accept-Language': 'en-US,en;q=0.9',
    'Cache-Control': 'no-cache',
    'Origin': 'https://catbox.moe',
    'Referer': 'https://catbox.moe/',
    'Sec-Ch-Ua': '"Chromium";v="137", "Not/A)Brand";v="24"',
    'Sec-Ch-Ua-Mobile': '?0',
    'Sec-Ch-Ua-Platform': '"Linux"',
    'Sec-Fetch-Dest': 'empty',
    'Sec-Fetch-Mode': 'cors',
    'Sec-Fetch-Site': 'same-origin',
    'X-Requested-With': 'XMLHttpRequest',
}

# Headers for mapple.rip segment downloads
MAPPLE_HEADERS = {
    "Referer": "https://mapple.rip/",
    "Origin": "https://mapple.rip",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

def get_session():
    """Configure requests session with connection pooling"""
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=50, pool_maxsize=50, max_retries=3)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers.update(MAPPLE_HEADERS)
    return session

def upload_to_catbox(chunk_data: bytes, filename: str) -> str:
    """Upload segment data to catbox.moe using curl_cffi with Chrome impersonation"""
    with tempfile.NamedTemporaryFile(suffix='.ts', delete=False) as tmp:
        tmp.write(chunk_data)
        tmp_path = tmp.name
    
    try:
        mp = CurlMime()
        mp.addpart(name='reqtype', data=b'fileupload')
        mp.addpart(name='userhash', data=b'')
        mp.addpart(
            name='fileToUpload',
            content_type='video/mp2t',
            filename=filename,
            local_path=tmp_path
        )
        
        response = cffi_requests.post(
            CATBOX_API,
            headers=CATBOX_HEADERS,
            multipart=mp,
            impersonate='chrome',
            timeout=60
        )
        
        mp.close()
        
        if response.status_code == 200:
            url = response.text.strip()
            if url.startswith('https://files.catbox.moe/'):
                return url
        logger.error(f"Catbox upload failed: {response.status_code} {response.text[:200]}")
        return None
    finally:
        os.unlink(tmp_path)

@app.route("/", methods=["GET"])
def health():
    """Health check endpoint"""
    return "Catbox upload service running", 200

@app.route("/upload", methods=["POST"])
def upload():
    """Upload a file chunk to catbox.moe via multipart form
    Expects: multipart form with 'file' field
    Returns: JSON with 'url' field containing catbox download URL
    """
    if 'file' not in request.files:
        return jsonify({"error": "No file provided"}), 400
    
    file = request.files['file']
    chunk_index = request.form.get('index', '0')
    filename = f"chunk_{chunk_index}.ts"
    
    chunk_data = file.read()
    url = upload_to_catbox(chunk_data, filename)
    
    if url:
        return jsonify({"url": url, "success": True})
    else:
        return jsonify({"error": "Upload failed", "success": False}), 500

@app.route("/segment_upload", methods=["POST"])
def segment_upload():
    """Download segment from mapple.rip and upload to catbox - drop-in replacement for Worker
    Expects: JSON {segmentUrl: str, index: int}
    Returns: JSON {url: str} - catbox download URL
    """
    data = request.get_json()
    if not data or 'segmentUrl' not in data or 'index' not in data:
        return jsonify({"error": "missing segmentUrl or index"}), 400
    
    segment_url = data['segmentUrl']
    chunk_index = data['index']
    
    # Download segment with mapple headers
    session = get_session()
    try:
        seg_res = session.get(segment_url, timeout=30)
        
        if seg_res.status_code == 412:
            return jsonify({"error": "Stream URL expired (412)", "status": "expired"}), 412
        if not seg_res.ok:
            return jsonify({"error": f"Segment download failed: {seg_res.status_code}"}), 500
        
        chunk_data = seg_res.content
        filename = f"chunk_{chunk_index}.ts"
        
        # Upload to catbox
        catbox_url = upload_to_catbox(chunk_data, filename)
        if catbox_url:
            return jsonify({"url": catbox_url})
        else:
            return jsonify({"error": "Catbox upload failed"}), 500
            
    except Exception as e:
        logger.error(f"Segment upload error: {e}")
        return jsonify({"error": str(e)}), 500

@app.route("/batch_upload", methods=["POST"])
def batch_upload():
    """Upload multiple chunks in parallel
    Expects: JSON array of {segmentUrl: str, index: int} or {data: base64, index: int}
    Returns: JSON array of {index: int, url: str, success: bool}
    """
    payload = request.get_json()
    if not payload or not isinstance(payload, list):
        return jsonify({"error": "Invalid payload"}), 400
    
    results = []
    session = get_session()
    
    def upload_one(item):
        try:
            chunk_index = item.get('index', 0)
            
            # Handle both segmentUrl (download + upload) and data (upload only)
            if 'segmentUrl' in item:
                # Download segment
                seg_res = session.get(item['segmentUrl'], timeout=30)
                if seg_res.status_code == 412:
                    return {"index": chunk_index, "error": "expired", "success": False}
                if not seg_res.ok:
                    return {"index": chunk_index, "error": f"download_failed: {seg_res.status_code}", "success": False}
                chunk_data = seg_res.content
            elif 'data' in item:
                chunk_data = base64.b64decode(item['data'])
            else:
                return {"index": chunk_index, "error": "no_data", "success": False}
            
            filename = f"chunk_{chunk_index}.ts"
            url = upload_to_catbox(chunk_data, filename)
            return {"index": chunk_index, "url": url, "success": bool(url)}
        except Exception as e:
            return {"index": item.get('index', 0), "error": str(e), "success": False}
    
    from concurrent.futures import ThreadPoolExecutor, as_completed
    # Process up to 40 parallel uploads
    with ThreadPoolExecutor(max_workers=40) as executor:
        futures = [executor.submit(upload_one, item) for item in payload]
        for future in as_completed(futures):
            results.append(future.result())
    
    return jsonify({"results": results})

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)