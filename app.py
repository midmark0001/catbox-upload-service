import os
import tempfile
from flask import Flask, request, jsonify
from curl_cffi import requests as cffi_requests, CurlMime

app = Flask(__name__)

# Catbox.moe upload endpoint - uses curl_cffi with Chrome impersonation
# to avoid 412 Precondition Failed (IP blocking)
CATBOX_API = "https://catbox.moe/user/api.php"

# Headers that mimic Chrome browser
HEADERS = {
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

def upload_chunk_to_catbox(chunk_data: bytes, chunk_index: int) -> str:
    """Upload HLS segment to catbox.moe using curl_cffi"""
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
            filename=f'chunk_{chunk_index}.ts',
            local_path=tmp_path
        )
        
        response = cffi_requests.post(
            CATBOX_API,
            headers=HEADERS,
            multipart=mp,
            impersonate='chrome',
            timeout=60
        )
        
        mp.close()
        
        if response.status_code == 200:
            url = response.text.strip()
            if url.startswith('https://files.catbox.moe/'):
                return url
        return None
    finally:
        os.unlink(tmp_path)

@app.route("/", methods=["GET"])
def health():
    """Health check endpoint"""
    return "Catbox upload service running", 200

@app.route("/upload", methods=["POST"])
def upload():
    """Upload a file chunk to catbox.moe
    Expects: multipart form with 'file' field
    Returns: JSON with 'url' field containing catbox download URL
    """
    if 'file' not in request.files:
        return jsonify({"error": "No file provided"}), 400
    
    file = request.files['file']
    chunk_index = request.form.get('index', '0')
    
    chunk_data = file.read()
    url = upload_chunk_to_catbox(chunk_data, int(chunk_index))
    
    if url:
        return jsonify({"url": url, "success": True})
    else:
        return jsonify({"error": "Upload failed", "success": False}), 500

@app.route("/batch_upload", methods=["POST"])
def batch_upload():
    """Upload multiple chunks in parallel
    Expects: JSON array of {data: base64, index: int}
    Returns: JSON array of {index: int, url: str}
    """
    import base64
    import concurrent.futures
    
    payload = request.get_json()
    if not payload or not isinstance(payload, list):
        return jsonify({"error": "Invalid payload"}), 400
    
    results = []
    
    def upload_one(item):
        try:
            chunk_data = base64.b64decode(item['data'])
            chunk_index = item.get('index', 0)
            url = upload_chunk_to_catbox(chunk_data, chunk_index)
            return {"index": chunk_index, "url": url, "success": bool(url)}
        except Exception as e:
            return {"index": item.get('index', 0), "error": str(e), "success": False}
    
    # Process up to 40 parallel uploads
    with concurrent.futures.ThreadPoolExecutor(max_workers=40) as executor:
        futures = [executor.submit(upload_one, item) for item in payload]
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())
    
    return jsonify({"results": results})

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)