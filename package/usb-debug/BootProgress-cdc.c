/* SPDX-License-Identifier: MIT */
/* The CDC-owned regions of the board's boot screen, extracted verbatim.
 *
 * These blocks live inside a much larger BootProgress.c that also draws the
 * text page, the PC samples, the touch overlay and the crash banner. Only the
 * parts the USB debug console needs are kept here, in source order, each with
 * the line range it came from. The board file stays authoritative: this copy is
 * what scripts/check-sheng-cdc-tools-host.py reads to confirm the panel still
 * names the transport's phase enum in enum order, so a phase added to the
 * transport cannot silently paint the wrong name or colour on the panel.
 *
 * It is an extract, not a translation unit: line(), BP_COLS, font, display and
 * cpu_number() come from the board file, so do not compile this on its own.
 *
 * Extracted from package/BootProgress.c of the sheng board tree, file version
 * 1484 lines.
 */

/* --- lines 157-162: the transport entry points the screen may call --- */
// sheng USB CDC debug transport (package/usb-debug/ShengUsbDebug.h): present only when CONFIG_XNU_NATIVE_USB_DEBUG=1.
extern int qcom_usb_debug_claimed(void) __attribute__((weak_import));
extern int qcom_usb_debug_describe(char *, unsigned) __attribute__((weak_import));
extern int qcom_usb_debug_screen_state(void) __attribute__((weak_import));
extern unsigned long qcom_usb_debug_write(const void *, unsigned long) __attribute__((weak_import));
extern void qcom_usb_debug_putc(char) __attribute__((weak_import));

/* --- lines 323-342: rows 12-15 carry the transport summary on a debug boot --- */
  // A USB CDC debug boot trades the four PC-sample rows for the transport state: a USB that never enumerates is then
  // still diagnosable from a photograph (phase, error, checkpoint, GCC gates, DWC3 id, SMMU bank, DTR, backlog). A build
  // without the transport, or a normal boot, keeps the samples unchanged.
  static char cdc_rows[4][BP_COLS];
  if (&qcom_usb_debug_claimed && qcom_usb_debug_claimed()) {
    char text[672];
    int n = &qcom_usb_debug_describe ? qcom_usb_debug_describe(text, sizeof(text)) : 0;
    if (n > 0) {
      unsigned row=0,col=0;
      for (int i=0;i<n && row<4;++i) {
        if (text[i]=='\n' || col==BP_COLS-1) {
          cdc_rows[row][col]=0; ++row; col=0;
          if (text[i]=='\n') continue;
        }
        cdc_rows[row][col++]=text[i];
      }
      if (col && row<4) { cdc_rows[row][col]=0; ++row; }
      for (unsigned i=row;i<4;++i) cdc_rows[i][0]=0;
    }
    for (unsigned i=0;i<4;++i) line(12+i,cdc_rows[i],0xff00ffcc);

/* --- lines 649-676: the console mirror and the checkpoint writer --- */
void boot_progress_putc(char c) {
  // While the boot screen is active it replaces the console character sink, so _cnputc never sees these bytes.
  // Mirror them here, before the display lock, so a busy screen cannot lose a log line on the USB transport.
  if (&qcom_usb_debug_putc) {
    if (c=='\n') qcom_usb_debug_putc('\r');
    qcom_usb_debug_putc(c);
  }
  if (!enabled || !take()) return;
  bp_char(&state,c);
  unsigned now=seconds();
  if (!started && !state.frozen && c=='\n' && now!=last_draw) draw(now);
  release();
}
void boot_progress_stage(const char *text) {
  if (&boot_log_startup_stage) boot_log_startup_stage(0, text);
  // The same checkpoint reaches the USB debug console first: this runs before the display lock and before any early
  // return below, so a stage the screen never draws still leaves a trace on the host. The transport only buffers.
  if (&qcom_usb_debug_write) {
    // Each checkpoint carries its own sequence number, CPU and device time. The console ring is a byte
    // stream shared by every CPU, so another CPU's kprintf can land inside this line; the stamp still
    // says which checkpoint it was, which CPU wrote it and when, so the splice is visible as one.
    char cdc[192];
    static unsigned cdc_seq;
    // cpu=-1 until the screen addon has started: the earliest bootstrap checkpoints must not reach
    // current_thread() before machine startup has given it a CPU number.
    int n=snprintf(cdc,sizeof(cdc),"[bp t=%u cpu=%d s=%u] %s\n",seconds(),started?cpu_number():-1,++cdc_seq,text?text:"-");
    if(n>0) qcom_usb_debug_write(cdc,(unsigned long)(n<(int)sizeof(cdc)?n:(int)sizeof(cdc)-1));
  }

/* --- lines 968-1077: the status window under the touch pad --- */
// The USB CDC status window under the touch pad: sheng's counterpart of the fuxi panel (dark frame, a colour
// block on the left edge carrying the phase colour, a title row and the transport's own rows). It sits in the
// right-hand strip below the pad, where the 120-column text page never paints, so a boot whose USB never
// enumerated still shows phase, error, checkpoint, GCC gates, endpoint state and backlog on a photograph. The rows
// are the same bounded summary rows 12-15 render, wrapped here at the spaces the summary already breaks on.
static void cdc_px_text(unsigned x0,unsigned top,const char *text,unsigned cols,uint32_t color,uint32_t background,unsigned zoom) {
  unsigned len=(unsigned)strlen(text),u=zoom*(unsigned)display.scale;
  for(unsigned x=0;x<cols;++x) {
    unsigned c=x<len?(unsigned char)text[x]:' ';if(c<32||c>126)c='?';
    uint64_t glyph=font[c-32];
    for(unsigned y=0;y<14;++y) {
      unsigned bits=y<6?(unsigned)(glyph>>(32+y*5)):y<12?(unsigned)(glyph>>((y-6)*5)):0;
      if(__atomic_load_n(&display.yield_requested,__ATOMIC_ACQUIRE))return;
      for(unsigned dx=0;dx<6;++dx) {
        uint32_t col=dx<5&&((bits>>dx)&1)?color:background;
        for(unsigned sy=0;sy<u;++sy)
          for(unsigned sx=0;sx<u;++sx)
            *(volatile uint32_t *)(display.frame+(uintptr_t)(top+y*u+sy)*display.stride+(x0+(x*6+dx)*u+sx)*4)=col;
      }
    }
  }
}
#define CDC_WINDOW_ROWS 10
#define CDC_WINDOW_COLS 72
// One logical summary line is longer than one row (the shim keeps them under 80 columns).
#define CDC_LINE_BYTES 192
// Wrap the summary to the panel width, moving whole words: the summary separates its fields with spaces, so a
// narrow panel carries a field to the next row instead of cutting it. Returns the number of rows used.
static unsigned cdc_wrap(const char *text,int n,unsigned cols,char rows[CDC_WINDOW_ROWS][CDC_WINDOW_COLS]) {
  unsigned row=0,len=0;
  char line[CDC_LINE_BYTES];
  for(int i=0;i<=n&&row<CDC_WINDOW_ROWS;++i) {
    char c=(i<n)?text[i]:'\n';
    if(c!='\r'&&c!='\n'&&len<sizeof(line)-1){line[len++]=c;continue;}
    // End of a logical line: place it on as many rows as it needs, breaking at the last space that fits and
    // cutting a word that cannot fit at all. The break space itself is dropped, so every field stays whole.
    unsigned at=0;
    while(at<len&&row<CDC_WINDOW_ROWS) {
      unsigned take=len-at;
      if(take>cols) {
        unsigned cut=at+cols;
        while(cut>at&&line[cut]!=' ')--cut;
        if(cut==at)cut=at+cols;
        take=cut-at;
      }
      memcpy(rows[row],line+at,take);
      rows[row][take]=0;
      ++row;at+=take;
      while(at<len&&line[at]==' ')++at;
    }
    len=0;
  }
  return row;
}
static void cdc_window_locked(void) {
  if(!display.bound || !display.frame || !display.scale)return;
  if(!(&qcom_usb_debug_screen_state) || !(&qcom_usb_debug_describe))return;
  // Only a debug boot shows the window: a normal boot keeps the native USB path and the page unchanged.
  if(!(&qcom_usb_debug_claimed) || !qcom_usb_debug_claimed())return;
  // Index order is the transport's qcom_usb_debug_phase enum: INSPECT and WAIT_PWR sit before a
  // PREPARING boot because a slot boot stops there, and STOPPED is last rather than fourth.
  static const char *const names[9]={"NOT_INIT","DISABLED","INSPECT","WAIT_PWR","PREPARING","ACTIVE","REFUSED","IO_FAILED","STOPPED"};
  int state=qcom_usb_debug_screen_state();
  const char *name=(state>=0&&state<9)?names[state]:"UNKNOWN";
  uint32_t accent=(state==5)?0xff00ff00:(state==3||state==4)?0xffffff00:0xffff0000;
  unsigned textEnd=BP_COLS*6*display.scale+8;
  unsigned padW=display.width>textEnd+40?display.width-textEnd-24:0;
  if(padW<240)return;
  unsigned zoom=display.scale>=2?1:2;
  unsigned cell=14*display.scale*zoom,block=12*display.scale*zoom;
  unsigned cols=(padW-block-16)/(6*display.scale*zoom);
  if(cols<24)return;
  if(cols>CDC_WINDOW_COLS-1)cols=CDC_WINDOW_COLS-1;
  // A refused read (another context owns the transport) keeps the previous text, like the fuxi panel.
  static char rows[CDC_WINDOW_ROWS][CDC_WINDOW_COLS];
  static unsigned count;
  char text[1152];   // 1024 is the transport summary; this holds it with room
  int n=qcom_usb_debug_describe(text,(unsigned)sizeof(text));
  if(n>0)count=cdc_wrap(text,n,cols,rows);
  unsigned h=((count?count:1)+1)*cell+20,padH=(unsigned)((uint64_t)padW*20320/30480),padY=display.height*45/100;
  unsigned top=padY+padH+14;
  if(top+h+8>=display.height)return;
  unsigned w=padW,x0=textEnd;
  // Flicker control: the panel is about 340k uncached stores at scale 3 and the overlay runs every 30 ms, while the
  // poll counter changes on every pass. Repaint on a state/text change at most once a second, plus one repair pass in
  // sixteen so a painter that ran over the panel cannot leave a hole for long.
  static uint32_t painted=~0u;static unsigned painted_at,passes;
  uint32_t sig=(uint32_t)state*131u+count;
  for(unsigned r=0;r<count;++r)for(unsigned i=0;i<cols&&rows[r][i];++i)sig=sig*131u+(unsigned char)rows[r][i];
  passes++;
  unsigned now=seconds();
  int repair=!(passes&15u);
  if(sig==painted&&!repair)return;
  if(!repair&&painted!=~0u&&now==painted_at)return;
  painted=sig;painted_at=now;
  uint32_t panel=0xff0d1117;
  for(unsigned y=0;y<h;++y) {
    if(__atomic_load_n(&display.yield_requested,__ATOMIC_ACQUIRE))return;
    for(unsigned x=0;x<w;++x) {
      uint32_t c=(y<2||y>=h-2||x<2||x>=w-2)?0xff4a5364:panel;
      if(x>=6&&x<block&&y>=6&&y<h-6)c=accent;
      *(volatile uint32_t *)(display.frame+(uintptr_t)(top+y)*display.stride+(x0+x)*4)=c;
    }
  }
  unsigned tx=x0+block+10,ty=top+10;
  char title[40];snprintf(title,sizeof(title),"USB CDC %s",name);
  cdc_px_text(tx,ty,title,cols,accent,panel,zoom);
  if(count)for(unsigned r=0;r<count;++r)cdc_px_text(tx,ty+(r+1)*cell,rows[r],cols,0xffe8eef6,panel,zoom);
  else cdc_px_text(tx,ty+cell,"no summary yet (transport not started)",cols,0xffe8eef6,panel,zoom);
}

/* --- lines 1273-1278: where the overlay pass paints the window --- */
  if(__atomic_exchange_n(&render_busy,1,__ATOMIC_ACQUIRE))return;
  ext_overlay_locked();
  crash_banner(seconds());
  if(&native_touch_stage_req && native_touch_stage_req)touch_overlay_locked();
  cdc_window_locked();
  __atomic_store_n(&render_busy,0,__ATOMIC_RELEASE);

