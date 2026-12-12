package pl.mieszkanie.kiosk;

import android.app.Activity;
import android.graphics.Color;
import android.media.MediaCodec;
import android.media.MediaFormat;
import android.util.Log;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.ViewGroup;
import android.widget.FrameLayout;

import java.io.BufferedInputStream;
import java.io.DataInputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;

/**
 * Odbiór obrazu z telefonu (aplikacja "Ekran na tablety") jako wideo H.264 - sprzętowy
 * dekoder Androida rysuje na SurfaceView nad oknem Kivy (cały ekran, czarne tło, obraz
 * wyśrodkowany z zachowaniem proporcji).
 *
 * Protokół (ScreenService w ekran_na_tablety): "GET /h264", odpowiedź "EKRAN264 1\n",
 * potem wiadomości [typ:1][czas_us:8][długość:4][dane]: 1 - konfiguracja (szerokość,
 * wysokość, SPS+PPS), 2 - klatka kluczowa, 3 - zwykła klatka.
 *
 * Python (kiosk/screencast.py) wywołuje start/stop i co chwilę odpytuje getState(),
 * isTouched() i getFrames() - bez wywołań zwrotnych przez JNI.
 */
public class H264Player {
    private static final String TAG = "OdbiorObrazu";
    private final Activity activity;
    private FrameLayout overlay;
    private SurfaceView view;
    private volatile Surface surface;
    private volatile boolean running;
    private volatile boolean touched;
    private volatile String state = "idle";
    private volatile int frames;
    private volatile int videoW;
    private volatile int videoH;
    private Socket socket;
    private MediaCodec decoder;

    public H264Player(Activity activity) {
        this.activity = activity;
    }

    public String getState() {
        return state;
    }

    public boolean isTouched() {
        return touched;
    }

    public int getFrames() {
        return frames;
    }

    public int getVideoWidth() {
        return videoW;
    }

    public int getVideoHeight() {
        return videoH;
    }

    public void start(final String host, final int port) {
        stop();
        running = true;
        touched = false;
        frames = 0;
        state = "connecting";
        activity.runOnUiThread(new Runnable() {
            @Override
            public void run() {
                createViews();
            }
        });
        new Thread(new Runnable() {
            @Override
            public void run() {
                loop(host, port);
            }
        }, "odbior-h264").start();
    }

    public void stop() {
        running = false;
        Socket s = socket;
        if (s != null) {
            try {
                s.close();
            } catch (IOException e) {
                // nic
            }
        }
        activity.runOnUiThread(new Runnable() {
            @Override
            public void run() {
                if (overlay != null && overlay.getParent() != null) {
                    ((ViewGroup) overlay.getParent()).removeView(overlay);
                }
                overlay = null;
                view = null;
            }
        });
    }

    // --- widok (wątek interfejsu) -----------------------------------------------------------
    private void createViews() {
        if (overlay != null) {
            return;
        }
        View.OnTouchListener touch = new View.OnTouchListener() {
            @Override
            public boolean onTouch(View v, MotionEvent e) {
                if (e.getAction() == MotionEvent.ACTION_UP) {
                    touched = true;
                }
                return true;
            }
        };
        overlay = new FrameLayout(activity);
        overlay.setBackgroundColor(Color.BLACK);
        overlay.setOnTouchListener(touch);
        view = new SurfaceView(activity);
        view.setZOrderOnTop(true);
        view.setOnTouchListener(touch);
        view.getHolder().addCallback(new SurfaceHolder.Callback() {
            @Override
            public void surfaceCreated(SurfaceHolder holder) {
                surface = holder.getSurface();
            }

            @Override
            public void surfaceChanged(SurfaceHolder holder, int format, int w, int h) {
                surface = holder.getSurface();
            }

            @Override
            public void surfaceDestroyed(SurfaceHolder holder) {
                surface = null;
            }
        });
        overlay.addView(view, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT, Gravity.CENTER));
        activity.addContentView(overlay, new ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
    }

    /** Widok wideo dopasowany do proporcji obrazu telefonu. */
    private void fitView(final int w, final int h) {
        activity.runOnUiThread(new Runnable() {
            @Override
            public void run() {
                if (overlay == null || view == null || w <= 0 || h <= 0) {
                    return;
                }
                int ow = overlay.getWidth();
                int oh = overlay.getHeight();
                if (ow <= 0 || oh <= 0) {
                    return;
                }
                float k = Math.min(ow / (float) w, oh / (float) h);
                FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams(
                        Math.round(w * k), Math.round(h * k), Gravity.CENTER);
                view.setLayoutParams(lp);
            }
        });
    }

    // --- odbiór i dekodowanie (osobny wątek) ------------------------------------------------
    private void loop(String host, int port) {
        try {
            Socket s = new Socket();
            socket = s;
            s.connect(new InetSocketAddress(host, port), 5000);
            s.setSoTimeout(8000);
            s.setTcpNoDelay(true);
            s.setReceiveBufferSize(512 * 1024);
            OutputStream out = s.getOutputStream();
            out.write(("GET /h264 HTTP/1.1\r\nHost: " + host + "\r\n\r\n").getBytes(StandardCharsets.US_ASCII));
            out.flush();
            DataInputStream in = new DataInputStream(new BufferedInputStream(s.getInputStream(), 256 * 1024));
            String head = readLine(in);
            if (head == null || !head.startsWith("EKRAN264")) {
                throw new IOException("nieznana odpowiedź: " + head);
            }
            state = "waiting";
            MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
            while (running) {
                int type = in.readUnsignedByte();
                long pts = in.readLong();
                int len = in.readInt();
                if (len < 0 || len > 8 * 1024 * 1024) {
                    throw new IOException("zła długość " + len);
                }
                byte[] data = new byte[len];
                in.readFully(data);
                if (type == 1) {
                    configure(data);
                } else if (decoder != null) {
                    feed(data, pts);
                    drainOutput(info);
                }
            }
        } catch (Exception e) {
            if (running) {
                Log.i(TAG, "koniec odbioru: " + e);
            }
        } finally {
            releaseDecoder();
            Socket s = socket;
            socket = null;
            if (s != null) {
                try {
                    s.close();
                } catch (IOException e) {
                    // nic
                }
            }
            state = "ended";
        }
    }

    private void configure(byte[] data) throws IOException {
        ByteBuffer b = ByteBuffer.wrap(data);
        int w = b.getInt();
        int h = b.getInt();
        byte[] csd = new byte[data.length - 8];
        b.get(csd);
        releaseDecoder();
        for (int i = 0; i < 60 && surface == null && running; i++) {
            try {
                Thread.sleep(50);                   // powierzchnia jeszcze powstaje
            } catch (InterruptedException e) {
                return;
            }
        }
        Surface sf = surface;
        if (sf == null) {
            throw new IOException("brak powierzchni wideo");
        }
        MediaFormat f = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, w, h);
        byte[][] parts = splitCsd(csd);
        f.setByteBuffer("csd-0", ByteBuffer.wrap(parts[0]));
        if (parts[1] != null) {
            f.setByteBuffer("csd-1", ByteBuffer.wrap(parts[1]));
        }
        decoder = MediaCodec.createDecoderByType(MediaFormat.MIMETYPE_VIDEO_AVC);
        decoder.configure(f, sf, null, 0);
        decoder.start();
        videoW = w;
        videoH = h;
        fitView(w, h);
        Log.i(TAG, "dekoder " + w + "x" + h);
    }

    /** SPS i PPS z bloku konfiguracji (Annex-B): {SPS, PPS} albo {całość, null}. */
    private static byte[][] splitCsd(byte[] csd) {
        int second = -1;
        for (int i = 4; i + 4 < csd.length; i++) {
            boolean start = csd[i] == 0 && csd[i + 1] == 0 && csd[i + 2] == 0 && csd[i + 3] == 1;
            if (start && (csd[i + 4] & 0x1f) == 8) {
                second = i;
                break;
            }
        }
        if (second < 0) {
            return new byte[][]{csd, null};
        }
        byte[] sps = new byte[second];
        byte[] pps = new byte[csd.length - second];
        System.arraycopy(csd, 0, sps, 0, second);
        System.arraycopy(csd, second, pps, 0, pps.length);
        return new byte[][]{sps, pps};
    }

    private void feed(byte[] data, long pts) {
        int idx = decoder.dequeueInputBuffer(20000);
        if (idx < 0) {
            return;                                 // dekoder zajęty - klatka pominięta
        }
        ByteBuffer in = decoder.getInputBuffer(idx);
        if (in == null) {
            return;
        }
        in.clear();
        in.put(data);
        decoder.queueInputBuffer(idx, 0, data.length, pts, 0);
    }

    private void drainOutput(MediaCodec.BufferInfo info) {
        while (true) {
            int idx = decoder.dequeueOutputBuffer(info, 0);
            if (idx < 0) {
                return;
            }
            decoder.releaseOutputBuffer(idx, true);   // od razu na ekran
            frames++;
            state = "playing";
        }
    }

    private void releaseDecoder() {
        MediaCodec d = decoder;
        decoder = null;
        if (d != null) {
            try {
                d.stop();
            } catch (Exception e) {
                // nic
            }
            d.release();
        }
    }

    private static String readLine(DataInputStream in) throws IOException {
        StringBuilder sb = new StringBuilder();
        int c;
        while ((c = in.read()) != -1 && c != '\n') {
            if (sb.length() < 256) {
                sb.append((char) c);
            }
        }
        return c == -1 && sb.length() == 0 ? null : sb.toString();
    }
}
