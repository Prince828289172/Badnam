import os
from main import app

if __name__ == '__app__':
    port = int(os.environ.get('PORT', 5000))
    print(f"🚀 Server starting on port {port}...")
    print(f"🌐 Open: http://0.0.0.0:{port}/login")
    app.run(host='0.0.0.0', port=port, threaded=True)
