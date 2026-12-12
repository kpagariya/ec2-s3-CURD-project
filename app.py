"""
Flask S3 Image Manager
A Flask application for managing images in AWS S3
"""
import json
import os
import uuid
from datetime import datetime, timezone
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, send_file, session, abort
import boto3
from botocore.exceptions import ClientError, NoCredentialsError
from werkzeug.utils import secure_filename
from io import BytesIO
from config import Config

app = Flask(__name__)
app.config.from_object(Config)

# Allowed file extensions
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp'}

# Post details (caption, likes, comments) live in the same bucket as small JSON files
META_PREFIX = '_meta/'
# CSS filters that can be applied to a post; the stored image is never modified
FILTERS = {
    'normal': 'none',
    'warm': 'sepia(0.3) saturate(1.4)',
    'cool': 'hue-rotate(15deg) saturate(0.9) brightness(1.05)',
    'vivid': 'saturate(1.7) contrast(1.1)',
    'fade': 'contrast(0.85) brightness(1.15) saturate(0.8)',
    'mono': 'grayscale(1) contrast(1.1)',
}
DEFAULT_USERNAME = 'my_gallery'

def get_s3_client():
    """Create and return an S3 client"""
    try:
        s3_client = boto3.client('s3', region_name='us-east-1')
        return s3_client
    except NoCredentialsError:
        return None

def allowed_file(filename):
    """Check if file extension is allowed"""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def generate_unique_filename(filename):
    """Generate a unique filename to avoid collisions"""
    ext = filename.rsplit('.', 1)[1].lower()
    unique_name = f"{uuid.uuid4().hex}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{ext}"
    return unique_name

def clean_text(value, limit):
    """Trim user supplied text to a maximum length"""
    return str(value or '').strip()[:limit]

def post_fields(data):
    """Pick the editable post fields out of form or JSON data"""
    fields = {}
    if 'caption' in data:
        fields['caption'] = clean_text(data['caption'], 2200)
    if 'location' in data:
        fields['location'] = clean_text(data['location'], 100)
    if 'filter' in data:
        chosen = str(data['filter'])
        fields['filter'] = chosen if chosen in FILTERS else 'normal'
    return fields

def load_meta(s3_client, key):
    """Read the details of a post, falling back to defaults if it has none"""
    meta = {
        'username': DEFAULT_USERNAME, 'caption': '', 'location': '', 'filter': 'normal',
        'likes': [], 'saves': [], 'comments': []
    }
    try:
        response = s3_client.get_object(Bucket=app.config['S3_BUCKET_NAME'], Key=f'{META_PREFIX}{key}.json')
        meta.update(json.loads(response['Body'].read()))
    except ClientError as e:
        # Only a missing file means "no details yet"; other errors must not overwrite them
        if e.response['Error']['Code'] != 'NoSuchKey':
            raise
    return meta

def save_meta(s3_client, key, meta):
    """Write the details of a post"""
    s3_client.put_object(
        Bucket=app.config['S3_BUCKET_NAME'],
        Key=f'{META_PREFIX}{key}.json',
        Body=json.dumps(meta).encode('utf-8'),
        ContentType='application/json'
    )

def delete_post(s3_client, key):
    """Delete an image together with its details"""
    bucket_name = app.config['S3_BUCKET_NAME']
    s3_client.delete_object(Bucket=bucket_name, Key=key)
    s3_client.delete_object(Bucket=bucket_name, Key=f'{META_PREFIX}{key}.json')

def get_visitor_id():
    """Identify a browser, so each one can like or save a post once"""
    if 'visitor_id' not in session:
        session['visitor_id'] = uuid.uuid4().hex
        session.permanent = True
    return session['visitor_id']

def time_ago(moment):
    """Format a datetime the way social feeds do"""
    seconds = max(0, int((datetime.now(timezone.utc) - moment).total_seconds()))
    for size, unit in ((604800, 'w'), (86400, 'd'), (3600, 'h'), (60, 'm')):
        if seconds >= size:
            return f'{seconds // size}{unit}'
    return 'now'

def is_image_key(key):
    """Check that a key names an uploaded image"""
    return allowed_file(key) and not key.startswith(META_PREFIX)

@app.route('/')
def index():
    """Home page - display upload form and list of images"""
    images = []
    error = None
    
    try:
        s3_client = get_s3_client()
        if s3_client:
            bucket_name = app.config['S3_BUCKET_NAME']
            response = s3_client.list_objects_v2(Bucket=bucket_name)
            
            visitor = get_visitor_id()
            objects = sorted(response.get('Contents', []), key=lambda o: o['LastModified'], reverse=True)
            for obj in objects:
                # Only show image files
                key = obj['Key']
                if not is_image_key(key):
                    continue
                meta = load_meta(s3_client, key)
                # Use Flask route to serve images (works with IAM roles)
                images.append({
                    'key': key,
                    'url': url_for('serve_image', key=key),
                    'age': time_ago(obj['LastModified']),
                    'last_modified': obj['LastModified'].strftime('%Y-%m-%d %H:%M:%S'),
                    'size_kb': round(obj['Size'] / 1024, 2),
                    'username': meta['username'],
                    'caption': meta['caption'],
                    'location': meta['location'],
                    'filter': meta['filter'],
                    'css_filter': FILTERS.get(meta['filter'], 'none'),
                    'like_count': len(meta['likes']),
                    'liked': visitor in meta['likes'],
                    'saved': visitor in meta['saves'],
                    'comments': meta['comments']
                })
        else:
            error = "Failed to connect to AWS S3. Check your credentials."
    except ClientError as e:
        error = f"AWS Error: {str(e)}"
    except Exception as e:
        error = f"Error: {str(e)}"
    
    return render_template('index.html', images=images, error=error, filters=FILTERS,
                           default_username=DEFAULT_USERNAME)

@app.route('/upload', methods=['POST'])
def upload():
    """Handle file upload to S3"""
    if 'file' not in request.files:
        flash('No file selected', 'error')
        return redirect(url_for('index'))
    
    file = request.files['file']
    
    if file.filename == '':
        flash('No file selected', 'error')
        return redirect(url_for('index'))
    
    if not allowed_file(file.filename):
        flash(f'Invalid file type. Allowed: {", ".join(ALLOWED_EXTENSIONS)}', 'error')
        return redirect(url_for('index'))
    
    try:
        s3_client = get_s3_client()
        if not s3_client:
            flash('Failed to connect to S3', 'error')
            return redirect(url_for('index'))
        
        # Generate unique filename
        original_filename = secure_filename(file.filename)
        unique_filename = generate_unique_filename(original_filename)
        
        # Upload to S3
        bucket_name = app.config['S3_BUCKET_NAME']
        s3_client.upload_fileobj(
            file,
            bucket_name,
            unique_filename,
            ExtraArgs={
                'ContentType': file.content_type,
                'Metadata': {'original_filename': original_filename}
            }
        )
        
        meta = load_meta(s3_client, unique_filename)
        meta.update(post_fields(request.form))
        meta['username'] = clean_text(request.form.get('username'), 30) or DEFAULT_USERNAME
        save_meta(s3_client, unique_filename, meta)
        
        flash('Your post has been shared', 'success')
    except ClientError as e:
        flash(f'Upload failed: {str(e)}', 'error')
    except Exception as e:
        flash(f'Error: {str(e)}', 'error')
    
    return redirect(url_for('index'))

@app.route('/delete/<path:key>', methods=['GET', 'POST'])
def delete(key):
    """Delete an image from S3"""
    try:
        s3_client = get_s3_client()
        if not s3_client:
            flash('Failed to connect to S3', 'error')
            return redirect(url_for('index'))
        
        delete_post(s3_client, key)
        flash('Post deleted', 'success')
    except ClientError as e:
        flash(f'Delete failed: {str(e)}', 'error')
    except Exception as e:
        flash(f'Error: {str(e)}', 'error')
    
    return redirect(url_for('index'))

@app.route('/image/<path:key>')
def serve_image(key):
    """Serve an image from S3 (for display in browser)"""
    try:
        s3_client = get_s3_client()
        if not s3_client:
            return "S3 connection failed", 500
        
        bucket_name = app.config['S3_BUCKET_NAME']
        response = s3_client.get_object(Bucket=bucket_name, Key=key)
        
        file_stream = BytesIO(response['Body'].read())
        content_type = response.get('ContentType', 'image/jpeg')
        
        return send_file(
            file_stream,
            mimetype=content_type
        )
    except Exception as e:
        return f"Error: {str(e)}", 404

@app.route('/download/<path:key>')
def download(key):
    """Download an image from S3"""
    try:
        s3_client = get_s3_client()
        if not s3_client:
            flash('Failed to connect to S3', 'error')
            return redirect(url_for('index'))
        
        bucket_name = app.config['S3_BUCKET_NAME']
        
        # Get the object
        response = s3_client.get_object(Bucket=bucket_name, Key=key)
        
        # Create a file-like object
        file_stream = BytesIO(response['Body'].read())
        
        return send_file(
            file_stream,
            as_attachment=True,
            download_name=key,
            mimetype=response['ContentType']
        )
    except ClientError as e:
        flash(f'Download failed: {str(e)}', 'error')
        return redirect(url_for('index'))
    except Exception as e:
        flash(f'Error: {str(e)}', 'error')
        return redirect(url_for('index'))

@app.route('/api/images')
def api_list_images():
    """API endpoint to list all images"""
    try:
        s3_client = get_s3_client()
        if not s3_client:
            return jsonify({'error': 'Failed to connect to S3'}), 500
        
        bucket_name = app.config['S3_BUCKET_NAME']
        response = s3_client.list_objects_v2(Bucket=bucket_name)
        
        images = []
        if 'Contents' in response:
            for obj in response['Contents']:
                key = obj['Key']
                if is_image_key(key):
                    images.append({
                        'key': key,
                        'size': obj['Size'],
                        'last_modified': obj['LastModified'].isoformat()
                    })
        
        return jsonify({'images': images, 'count': len(images)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/upload', methods=['POST'])
def api_upload():
    """API endpoint for file upload"""
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400
    
    file = request.files['file']
    
    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400
    
    if not allowed_file(file.filename):
        return jsonify({'error': f'Invalid file type. Allowed: {", ".join(ALLOWED_EXTENSIONS)}'}), 400
    
    try:
        s3_client = get_s3_client()
        if not s3_client:
            return jsonify({'error': 'Failed to connect to S3'}), 500
        
        original_filename = secure_filename(file.filename)
        unique_filename = generate_unique_filename(original_filename)
        
        bucket_name = app.config['S3_BUCKET_NAME']
        s3_client.upload_fileobj(
            file,
            bucket_name,
            unique_filename,
            ExtraArgs={
                'ContentType': file.content_type,
                'Metadata': {'original_filename': original_filename}
            }
        )
        
        meta = load_meta(s3_client, unique_filename)
        meta.update(post_fields(request.form))
        meta['username'] = clean_text(request.form.get('username'), 30) or DEFAULT_USERNAME
        save_meta(s3_client, unique_filename, meta)
        
        return jsonify({
            'message': 'Upload successful',
            'filename': unique_filename,
            'original_filename': original_filename
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/delete/<path:key>', methods=['DELETE'])
def api_delete(key):
    """API endpoint to delete an image"""
    try:
        s3_client = get_s3_client()
        if not s3_client:
            return jsonify({'error': 'Failed to connect to S3'}), 500
        
        delete_post(s3_client, key)
        
        return jsonify({'message': f'Successfully deleted: {key}'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

def change_post(key, change):
    """Load a post's details, apply a change, save them and return the result"""
    if not is_image_key(key):
        abort(404)
    try:
        s3_client = get_s3_client()
        if not s3_client:
            return jsonify({'error': 'Failed to connect to S3'}), 500
        try:
            s3_client.head_object(Bucket=app.config['S3_BUCKET_NAME'], Key=key)
        except ClientError as e:
            if e.response['Error']['Code'] in ('404', 'NoSuchKey'):
                return jsonify({'error': 'Post not found'}), 404
            raise
        meta = load_meta(s3_client, key)
        result = change(meta)
        save_meta(s3_client, key, meta)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500

def json_body():
    """Return the JSON object sent with a request"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    return data

def toggle(meta, name, visitor):
    """Add or remove a visitor from a list and report the new state"""
    active = visitor not in meta[name]
    if active:
        meta[name].append(visitor)
    else:
        meta[name].remove(visitor)
    return {'active': active, 'count': len(meta[name])}

@app.route('/api/posts/<path:key>', methods=['PUT'])
def api_update_post(key):
    """API endpoint to edit a post's caption, location or filter"""
    fields = post_fields(json_body())
    if not fields:
        return jsonify({'error': 'Nothing to update'}), 400

    def change(meta):
        meta.update(fields)
        return {name: meta[name] for name in ('caption', 'location', 'filter')}

    return change_post(key, change)

@app.route('/api/posts/<path:key>/<any(like, save):action>', methods=['POST'])
def api_toggle(key, action):
    """API endpoint to like/unlike or save/unsave a post"""
    json_body()
    visitor = get_visitor_id()
    return change_post(key, lambda meta: toggle(meta, f'{action}s', visitor))

@app.route('/api/posts/<path:key>/comments', methods=['POST'])
def api_add_comment(key):
    """API endpoint to comment on a post"""
    data = json_body()
    text = clean_text(data.get('text'), 500)
    if not text:
        return jsonify({'error': 'Comment cannot be empty'}), 400
    comment = {
        'id': uuid.uuid4().hex,
        'username': clean_text(data.get('username'), 30) or DEFAULT_USERNAME,
        'text': text
    }

    def change(meta):
        meta['comments'].append(comment)
        return comment

    return change_post(key, change)

@app.route('/api/posts/<path:key>/comments/<comment_id>', methods=['DELETE'])
def api_delete_comment(key, comment_id):
    """API endpoint to delete a comment"""
    def change(meta):
        meta['comments'] = [c for c in meta['comments'] if c['id'] != comment_id]
        return {'message': 'Comment deleted'}

    return change_post(key, change)

@app.route('/health')
def health():
    """Health check endpoint for monitoring"""
    return jsonify({
        'status': 'healthy',
        'timestamp': datetime.now().isoformat(),
        'service': 'S3 Image Manager'
    })

@app.route('/health/s3')
def health_s3():
    """S3 connectivity health check"""
    try:
        s3_client = get_s3_client()
        if not s3_client:
            return jsonify({'status': 'unhealthy', 'error': 'No credentials'}), 500
        
        bucket_name = app.config['S3_BUCKET_NAME']
        s3_client.head_bucket(Bucket=bucket_name)
        
        return jsonify({
            'status': 'healthy',
            'bucket': bucket_name,
            'timestamp': datetime.now().isoformat()
        })
    except Exception as e:
        return jsonify({'status': 'unhealthy', 'error': str(e)}), 500

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    debug = os.environ.get('FLASK_DEBUG', 'False').lower() == 'true'
    app.run(host='0.0.0.0', port=port, debug=debug)

