#!/usr/bin/env python3
"""
FAT12/FAT32 镜像管理工具 - 完全ncurses界面版
支持：双格式、目录遍历、文件操作、QCOW2 Unmap、Tab补全、多选批量操作
所有功能都在ncurses界面内完成
"""

import sys
import os
import struct
import subprocess
import readline
import curses
from datetime import datetime
from pathlib import Path

# ==================== Tab补全功能（使用绝对路径）====================
def path_completer(text, state):
    """文件路径补全函数（使用绝对路径）"""
    line = readline.get_line_buffer()
    
    if not text:
        search_path = os.getcwd()
    else:
        if text.startswith('/'):
            search_path = text
        else:
            search_path = os.path.abspath(text)
    
    dirname, basename = os.path.split(search_path)
    if not dirname:
        dirname = os.getcwd()
    
    try:
        items = os.listdir(dirname)
    except (FileNotFoundError, PermissionError):
        return None
    
    matches = []
    for item in items:
        if item.startswith(basename):
            full_path = os.path.join(dirname, item)
            abs_path = os.path.abspath(full_path)
            if os.path.isdir(abs_path):
                matches.append(abs_path + '/')
            else:
                matches.append(abs_path)
    
    if state < len(matches):
        return matches[state]
    return None

def enable_tab_completion():
    readline.set_completer(path_completer)
    readline.parse_and_bind('tab: complete')
    readline.set_completer_delims(' \t\n;')

def disable_tab_completion():
    readline.set_completer(None)

# ==================== FAT 文件系统代码（保持不变）====================
DISK_FORMATS = {
    '360K': {'total_sectors': 720, 'sectors_per_cluster': 2, 'reserved_sectors': 1, 'fats': 2, 'root_entries': 112, 'media_descriptor': 0xFD, 'sectors_per_fat': 2, 'fs_type': 'FAT12'},
    '720K': {'total_sectors': 1440, 'sectors_per_cluster': 2, 'reserved_sectors': 1, 'fats': 2, 'root_entries': 112, 'media_descriptor': 0xF9, 'sectors_per_fat': 3, 'fs_type': 'FAT12'},
    '1.2M': {'total_sectors': 2400, 'sectors_per_cluster': 1, 'reserved_sectors': 1, 'fats': 2, 'root_entries': 224, 'media_descriptor': 0xF9, 'sectors_per_fat': 7, 'fs_type': 'FAT12'},
    '1.44M': {'total_sectors': 2880, 'sectors_per_cluster': 1, 'reserved_sectors': 1, 'fats': 2, 'root_entries': 224, 'media_descriptor': 0xF0, 'sectors_per_fat': 9, 'fs_type': 'FAT12'},
    '2.88M': {'total_sectors': 5760, 'sectors_per_cluster': 2, 'reserved_sectors': 1, 'fats': 2, 'root_entries': 224, 'media_descriptor': 0xF0, 'sectors_per_fat': 9, 'fs_type': 'FAT12'},
    'FAT32': {'total_sectors': 8388608, 'sectors_per_cluster': 8, 'reserved_sectors': 32, 'fats': 2, 'root_entries': 0, 'media_descriptor': 0xF8, 'sectors_per_fat': 8192, 'root_cluster': 2, 'fs_type': 'FAT32'}
}

SECTOR_SIZE = 512

class FatHandler:
    def __init__(self, config):
        self.config = config
    
    def read_fat(self, image, cluster):
        raise NotImplementedError
    
    def write_fat(self, image, cluster, value):
        raise NotImplementedError
    
    def free_cluster_chain(self, image, start_cluster):
        chain = []
        cluster = start_cluster
        while True:
            next_cluster = self.read_fat(image, cluster)
            self.write_fat(image, cluster, 0)
            chain.append(cluster)
            if self.is_eof(next_cluster):
                break
            cluster = next_cluster
        return chain
    
    def is_eof(self, cluster):
        raise NotImplementedError

class Fat12Handler(FatHandler):
    def read_fat(self, image, cluster):
        offset = image.fat1_start + cluster * 3 // 2
        val = struct.unpack('<H', image.image[offset:offset+2])[0]
        return (val >> 4) if cluster & 1 else (val & 0x0FFF)
    
    def write_fat(self, image, cluster, value):
        offset = image.fat1_start + cluster * 3 // 2
        lo, hi = value & 0xFF, (value >> 8) & 0x0F
        if cluster & 1:
            image.image[offset] = (image.image[offset] & 0x0F) | (hi << 4)
            image.image[offset+1] = lo
        else:
            image.image[offset] = lo
            image.image[offset+1] = (image.image[offset+1] & 0xF0) | hi
    
    def is_eof(self, cluster):
        return cluster >= 0xFF8

class Fat32Handler(FatHandler):
    def read_fat(self, image, cluster):
        offset = image.fat1_start + cluster * 4
        return struct.unpack('<I', image.image[offset:offset+4])[0] & 0x0FFFFFFF
    
    def write_fat(self, image, cluster, value):
        offset = image.fat1_start + cluster * 4
        image.image[offset:offset+4] = struct.pack('<I', value & 0x0FFFFFFF)
    
    def is_eof(self, cluster):
        return cluster >= 0x0FFFFFF8

class FatImage:
    def __init__(self, image_path, format_name=None):
        self.image_path = image_path
        self.qcow2_mode = False
        
        if image_path.lower().endswith('.qcow2'):
            self.qcow2_mode = True
        
        with open(image_path, 'rb') as f:
            self.image = bytearray(f.read())
        
        self.size = len(self.image)
        
        if format_name:
            self.format_name = format_name.upper()
        else:
            self.format_name = self._detect_format()
        
        if self.format_name not in DISK_FORMATS:
            raise ValueError(f"未知格式: {self.format_name}")
        
        self.config = DISK_FORMATS[self.format_name]
        self.fs_type = self.config['fs_type']
        self._calculate_offsets()
        
        if self.fs_type == 'FAT12':
            self.fat_handler = Fat12Handler(self.config)
        else:
            self.fat_handler = Fat32Handler(self.config)
        
        expected_size = self.config['total_sectors'] * SECTOR_SIZE
        if self.size != expected_size and not self.qcow2_mode:
            raise ValueError(f"镜像大小不匹配: 期望 {expected_size} 字节, 实际 {self.size} 字节")
    
    def _detect_format(self):
        sectors = self.size // SECTOR_SIZE
        for name, cfg in DISK_FORMATS.items():
            if cfg['total_sectors'] == sectors:
                return name
        raise ValueError(f"无法识别的镜像大小: {self.size} 字节")
    
    def _calculate_offsets(self):
        cfg = self.config
        self.fat1_start = cfg['reserved_sectors'] * SECTOR_SIZE
        self.fat_size = cfg['sectors_per_fat'] * SECTOR_SIZE
        self.fat2_start = self.fat1_start + self.fat_size
        
        if self.fs_type == 'FAT12':
            self.root_start = self.fat2_start + self.fat_size
            self.root_size = cfg['root_entries'] * 32
            self.data_start = self.root_start + self.root_size
        else:
            self.root_start = 0
            self.root_size = 0
            self.data_start = self.fat2_start + self.fat_size
        
        data_sectors = cfg['total_sectors'] - (self.data_start // SECTOR_SIZE)
        self.max_cluster = data_sectors // cfg['sectors_per_cluster'] + 1
    
    def write_back(self):
        with open(self.image_path, 'wb') as f:
            f.write(self.image)
    
    def read_fat(self, cluster):
        return self.fat_handler.read_fat(self, cluster)
    
    def write_fat(self, cluster, value):
        self.fat_handler.write_fat(self, cluster, value)
    
    def free_cluster_chain(self, start_cluster):
        return self.fat_handler.free_cluster_chain(self, start_cluster)
    
    def find_free_cluster(self):
        for c in range(2, self.max_cluster + 1):
            if self.read_fat(c) == 0:
                return c
        raise RuntimeError("磁盘已满")
    
    def alloc_cluster_chain(self, size):
        sectors_needed = (size + SECTOR_SIZE - 1) // SECTOR_SIZE
        clusters_needed = (sectors_needed + self.config['sectors_per_cluster'] - 1) // self.config['sectors_per_cluster']
        
        clusters = []
        for _ in range(clusters_needed):
            clusters.append(self.find_free_cluster())
        
        for i in range(len(clusters) - 1):
            self.write_fat(clusters[i], clusters[i+1])
        self.write_fat(clusters[-1], 0x0FFFFFFF if self.fs_type == 'FAT32' else 0xFFF)
        return clusters
    
    def name_to_83(self, name):
        name = name.upper()
        if '.' in name:
            base, ext = name.split('.', 1)
        else:
            base, ext = name, ''
        return (base[:8].ljust(8) + ext[:3].ljust(3)).encode()
    
    def get_dir_entries(self, cluster):
        entries = []
        
        if self.fs_type == 'FAT12':
            if cluster == 0:
                offset = self.root_start
                max_entries = self.config['root_entries']
            else:
                offset = self.data_start + (cluster - 2) * SECTOR_SIZE * self.config['sectors_per_cluster']
                max_entries = (SECTOR_SIZE * self.config['sectors_per_cluster']) // 32
        else:
            if cluster == 0:
                cluster = self.config['root_cluster']
            offset = self.data_start + (cluster - 2) * SECTOR_SIZE * self.config['sectors_per_cluster']
            max_entries = (SECTOR_SIZE * self.config['sectors_per_cluster']) // 32
        
        for i in range(max_entries):
            entry_offset = offset + i * 32
            if entry_offset + 32 > len(self.image):
                break
            
            entry = self.image[entry_offset:entry_offset+32]
            first_byte = entry[0]
            if first_byte != 0x00 and first_byte != 0xE5:
                entries.append((entry_offset, entry))
        return entries
    
    def find_entry(self, parent_cluster, name):
        name_83 = self.name_to_83(name)
        entries = self.get_dir_entries(parent_cluster)
        for offset, entry in entries:
            if len(entry) >= 11 and entry[:11] == name_83:
                return offset, entry
        return None, None
    
    def find_free_dir_entry(self, cluster):
        if self.fs_type == 'FAT12':
            if cluster == 0:
                offset = self.root_start
                max_entries = self.config['root_entries']
            else:
                offset = self.data_start + (cluster - 2) * SECTOR_SIZE * self.config['sectors_per_cluster']
                max_entries = (SECTOR_SIZE * self.config['sectors_per_cluster']) // 32
        else:
            if cluster == 0:
                cluster = self.config['root_cluster']
            offset = self.data_start + (cluster - 2) * SECTOR_SIZE * self.config['sectors_per_cluster']
            max_entries = (SECTOR_SIZE * self.config['sectors_per_cluster']) // 32
        
        for i in range(max_entries):
            entry_offset = offset + i * 32
            if entry_offset + 1 > len(self.image):
                break
            if self.image[entry_offset] == 0x00 or self.image[entry_offset] == 0xE5:
                return entry_offset
        return None
    
    def delete_entry(self, parent_cluster, name, recursive=False):
        entry_offset, entry = self.find_entry(parent_cluster, name)
        if not entry_offset:
            raise FileNotFoundError(f"找不到 '{name}'")
        
        is_dir = bool(entry[11] & 0x10)
        start_cluster = struct.unpack('<H', entry[26:28])[0] if self.fs_type == 'FAT12' else struct.unpack('<I', entry[26:28] + b'\x00\x00')[0]
        
        if is_dir:
            sub_entries = self.get_dir_entries(start_cluster)
            has_content = False
            for _, sub_entry in sub_entries:
                if sub_entry[0] not in (0x00, 0xE5, ord('.')):
                    has_content = True
                    break
            
            if has_content and not recursive:
                raise OSError(f"目录 '{name}' 不为空，使用递归删除")
            
            if has_content:
                self.delete_entry_recursive(start_cluster)
            
            self.image[entry_offset] = 0xE5
            self.free_cluster_chain(start_cluster)
        else:
            self.image[entry_offset] = 0xE5
            freed_clusters = self.free_cluster_chain(start_cluster)
            if self.qcow2_mode:
                self.qcow2_unmap(freed_clusters)
        
        return True
    
    def delete_entry_recursive(self, cluster):
        entries = self.get_dir_entries(cluster)
        for offset, entry in entries:
            if entry[0] in (0x00, 0xE5, ord('.')):
                continue
            is_dir = bool(entry[11] & 0x10)
            start_cluster = struct.unpack('<H', entry[26:28])[0] if self.fs_type == 'FAT12' else struct.unpack('<I', entry[26:28] + b'\x00\x00')[0]
            if is_dir:
                self.delete_entry_recursive(start_cluster)
            else:
                freed_clusters = self.free_cluster_chain(start_cluster)
                if self.qcow2_mode:
                    self.qcow2_unmap(freed_clusters)
            self.image[offset] = 0xE5
    
    def qcow2_unmap(self, clusters):
        if not self.qcow2_mode:
            return
        try:
            subprocess.run(['qemu-img', '--version'], capture_output=True, check=True)
        except:
            return
        
        for cluster in clusters:
            offset = self.data_start + (cluster - 2) * SECTOR_SIZE * self.config['sectors_per_cluster']
            length = SECTOR_SIZE * self.config['sectors_per_cluster']
            try:
                subprocess.run(['qemu-img', 'unmap', '-f', 'qcow2', '--offset', str(offset), '--length', str(length), self.image_path], capture_output=True)
            except:
                pass
    
    def list_directory(self, cluster=0):
        entries = self.get_dir_entries(cluster)
        result = []
        for offset, entry in entries:
            if len(entry) < 11:
                continue
            try:
                short_name = entry[:11].decode('ascii', errors='replace').strip()
                is_dir = bool(entry[11] & 0x10)
                size = struct.unpack('<I', entry[28:32])[0] if not is_dir and len(entry) >= 32 else 0
                result.append({'name': short_name, 'is_dir': is_dir, 'size': size, 'offset': offset, 'entry': entry})
            except (UnicodeDecodeError, struct.error):
                result.append({'name': '<invalid>', 'is_dir': False, 'size': 0, 'offset': offset, 'entry': entry})
        return sorted(result, key=lambda x: (not x['is_dir'], x['name'].lower()))
    
    def create_directory(self, parent_cluster, name):
        cluster = self.find_free_cluster()
        self.write_fat(cluster, 0x0FFFFFFF if self.fs_type == 'FAT32' else 0xFFF)
        data_offset = self.data_start + (cluster - 2) * SECTOR_SIZE * self.config['sectors_per_cluster']
        
        if data_offset + SECTOR_SIZE * self.config['sectors_per_cluster'] > len(self.image):
            raise RuntimeError("磁盘空间不足")
            
        self.image[data_offset:data_offset + SECTOR_SIZE * self.config['sectors_per_cluster']] = b'\x00' * (SECTOR_SIZE * self.config['sectors_per_cluster'])
        
        dot_entry = b'.       \x10\x00\x00\x00\x00\x00\x00\x00'
        dot_dot_entry = b'..      \x10\x00\x00\x00\x00\x00\x00\x00'
        self.image[data_offset:data_offset+32] = dot_entry
        self.image[data_offset+26:data_offset+28] = struct.pack('<H', cluster) if self.fs_type == 'FAT12' else struct.pack('<I', cluster)[:2]
        self.image[data_offset+32:data_offset+64] = dot_dot_entry
        parent_cluster_for_dotdot = parent_cluster if parent_cluster != 0 else 0
        self.image[data_offset+32+26:data_offset+32+28] = struct.pack('<H', parent_cluster_for_dotdot) if self.fs_type == 'FAT12' else struct.pack('<I', parent_cluster_for_dotdot)[:2]
        
        self.create_dir_entry(parent_cluster, name, 0x10, cluster, 0)
        return cluster
    
    def create_dir_entry(self, parent_cluster, name, attr, cluster, size=0):
        short_name = self.name_to_83(name)
        entry_offset = self.find_free_dir_entry(parent_cluster)
        if entry_offset is None:
            raise RuntimeError("目录已满")
        
        self.image[entry_offset:entry_offset+11] = short_name
        self.image[entry_offset+11] = attr
        now = datetime.now()
        time_val = (now.hour << 11) | (now.minute << 5) | (now.second // 2)
        date_val = ((now.year - 1980) << 9) | (now.month << 5) | now.day
        self.image[entry_offset+14:entry_offset+16] = struct.pack('<H', time_val)
        self.image[entry_offset+16:entry_offset+18] = struct.pack('<H', date_val)
        self.image[entry_offset+18:entry_offset+20] = struct.pack('<H', date_val)
        self.image[entry_offset+22:entry_offset+24] = struct.pack('<H', time_val)
        self.image[entry_offset+24:entry_offset+26] = struct.pack('<H', time_val)
        
        if self.fs_type == 'FAT12':
            self.image[entry_offset+26:entry_offset+28] = struct.pack('<H', cluster)
        else:
            self.image[entry_offset+26:entry_offset+28] = struct.pack('<I', cluster)[:2]
            self.image[entry_offset+20:entry_offset+22] = struct.pack('<I', cluster)[2:4]
        
        self.image[entry_offset+28:entry_offset+32] = struct.pack('<I', size)
        return entry_offset
    
    def write_file_data(self, clusters, source_path):
        with open(source_path, 'rb') as f:
            for cluster in clusters:
                offset = self.data_start + (cluster - 2) * SECTOR_SIZE * self.config['sectors_per_cluster']
                data = f.read(SECTOR_SIZE * self.config['sectors_per_cluster'])
                if data:
                    if offset + len(data) <= len(self.image):
                        self.image[offset:offset+len(data)] = data
    
    def read_file_data(self, start_cluster, size):
        data = bytearray()
        cluster = start_cluster
        bytes_read = 0
        
        while bytes_read < size:
            offset = self.data_start + (cluster - 2) * SECTOR_SIZE * self.config['sectors_per_cluster']
            bytes_to_read = min(SECTOR_SIZE * self.config['sectors_per_cluster'], size - bytes_read)
            chunk = self.image[offset:offset+bytes_to_read]
            data.extend(chunk)
            bytes_read += len(chunk)
            
            next_cluster = self.read_fat(cluster)
            if self.fat_handler.is_eof(next_cluster):
                break
            cluster = next_cluster
        
        return bytes(data[:size])
    
    def ensure_dir_exists(self, path):
        parts = [p for p in path.strip('/').split('/') if p]
        current_cluster = 0
        for part in parts:
            found = False
            entries = self.get_dir_entries(current_cluster)
            for _, entry in entries:
                if len(entry) >= 11 and entry[11] & 0x10:
                    try:
                        short_name = entry[:11].decode('ascii', errors='replace').strip()
                        if short_name.rstrip().upper() == part.upper():
                            current_cluster = struct.unpack('<H', entry[26:28])[0] if self.fs_type == 'FAT12' else struct.unpack('<I', entry[26:28] + b'\x00\x00')[0]
                            found = True
                            break
                    except:
                        continue
            if not found:
                current_cluster = self.create_directory(current_cluster, part)
        return current_cluster

# ==================== ncurses 界面（完全版）====================
class NcursesUI:
    def __init__(self):
        self.image = None
        self.current_path = "/"
        self.current_cluster = 0
        self.marked_entries = set()
        self.cursor_index = 0
        self.vim_mode = False
        self.vim_start_index = 0
        self.scroll_offset = 0
        self.status_message = ""
        self.screen = None
        self.main_win = None
        self.status_win = None
        self.header_win = None
        self.height = 0
        self.width = 0
        
    def safe_addstr(self, win, y, x, text, attr=0):
        """安全地添加字符串到窗口，防止越界"""
        try:
            if win is None:
                return
            max_y, max_x = win.getmaxyx()
            if y < 0 or y >= max_y or x < 0 or x >= max_x:
                return
            # 确保文本不会超出窗口边界
            available_width = max_x - x
            if available_width <= 0:
                return
            safe_text = text[:available_width]
            win.addstr(y, x, safe_text, attr)
        except curses.error:
            pass
    
    def init_curses(self):
        """初始化curses"""
        self.screen = curses.initscr()
        curses.noecho()
        curses.cbreak()
        curses.start_color()
        self.screen.keypad(True)
        
        # 初始化颜色（检查是否支持颜色）
        if curses.has_colors():
            try:
                curses.use_default_colors()
                curses.init_pair(1, curses.COLOR_WHITE, curses.COLOR_BLUE)    # 标题栏
                curses.init_pair(2, curses.COLOR_BLACK, curses.COLOR_CYAN)   # 状态栏
                curses.init_pair(3, curses.COLOR_GREEN, curses.COLOR_BLACK)  # 目录
                curses.init_pair(4, curses.COLOR_YELLOW, curses.COLOR_BLACK) # 文件
                curses.init_pair(5, curses.COLOR_RED, curses.COLOR_BLACK)    # 错误/警告
                curses.init_pair(6, curses.COLOR_CYAN, curses.COLOR_BLACK)   # 选中项
                curses.init_pair(7, curses.COLOR_BLACK, curses.COLOR_WHITE)  # 反转
            except curses.error:
                # 如果颜色初始化失败，继续使用无颜色模式
                pass
        
        # 获取屏幕尺寸
        self.height, self.width = self.screen.getmaxyx()
        
        # 创建窗口（确保尺寸合理）
        header_height = min(3, self.height)
        status_height = 1
        main_height = max(1, self.height - header_height - status_height)
        
        self.header_win = curses.newwin(header_height, self.width, 0, 0)
        self.main_win = curses.newwin(main_height, self.width, header_height, 0)
        self.status_win = curses.newwin(status_height, self.width, self.height - status_height, 0)
        
        self.main_win.keypad(True)
        self.main_win.scrollok(True)
        
    def cleanup_curses(self):
        """清理curses"""
        try:
            if self.screen:
                curses.nocbreak()
                self.screen.keypad(False)
                curses.echo()
                curses.endwin()
        except:
            pass
    
    def format_size(self, size_bytes):
        if size_bytes == 0:
            return "0 B"
        units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
        i = 0
        while size_bytes >= 1024 and i < len(units)-1:
            size_bytes /= 1024.0
            i += 1
        return f"{size_bytes:.2f} {units[i]}" if i > 0 else f"{int(size_bytes)} {units[i]}"
    
    def draw_header(self):
        """绘制标题栏"""
        if not self.header_win:
            return
            
        self.header_win.erase()
        
        # 背景色
        try:
            self.header_win.bkgd(' ', curses.color_pair(1))
        except:
            self.header_win.bkgd(' ')
        
        # 标题
        title = "FAT12/FAT32 镜像管理工具 (ncurses版)"
        self.safe_addstr(self.header_win, 0, 1, title, curses.A_BOLD)
        
        # 镜像信息
        if self.image:
            info = f"镜像: {os.path.basename(self.image.image_path)} | 格式: {self.image.format_name} ({self.image.fs_type})"
            self.safe_addstr(self.header_win, 1, 1, info)
            
            path_info = f"路径: {self.current_path}"
            if self.marked_entries:
                path_info += f" | 已选择: {len(self.marked_entries)} 项"
            if self.vim_mode:
                path_info += " | [VIM模式]"
            self.safe_addstr(self.header_win, 2, 1, path_info)
        else:
            self.safe_addstr(self.header_win, 1, 1, "未打开镜像")
        
        self.header_win.refresh()
    
    def draw_status(self, message=""):
        """绘制状态栏"""
        if not self.status_win:
            return
            
        self.status_win.erase()
        
        try:
            self.status_win.bkgd(' ', curses.color_pair(2))
        except:
            self.status_win.bkgd(' ')
        
        if message:
            self.safe_addstr(self.status_win, 0, 1, message)
        else:
            help_text = "↑↓:移动 | Space:选择 | Enter:进入 | a:全选 n:清空 | v:Vim模式 | q:退出 | F1:帮助"
            self.safe_addstr(self.status_win, 0, 1, help_text)
        
        self.status_win.refresh()
    
    def draw_file_list(self):
        """绘制文件列表"""
        if not self.main_win:
            return
            
        self.main_win.erase()
        
        if not self.image:
            msg = "请按 'o' 打开镜像文件"
            self.safe_addstr(self.main_win, 0, 1, msg, curses.A_BOLD)
            self.main_win.refresh()
            return
        
        try:
            entries = self.image.list_directory(self.current_cluster)
        except Exception as e:
            self.show_error(f"读取目录失败: {e}")
            return
        
        if not entries:
            self.safe_addstr(self.main_win, 0, 1, "(空目录)")
            self.main_win.refresh()
            return
        
        height, width = self.main_win.getmaxyx()
        
        # 确保光标在有效范围内
        self.cursor_index = max(0, min(self.cursor_index, len(entries) - 1))
        
        # 计算可见区域
        visible_lines = max(1, height - 1)
        if self.cursor_index < self.scroll_offset:
            self.scroll_offset = self.cursor_index
        elif self.cursor_index >= self.scroll_offset + visible_lines:
            self.scroll_offset = self.cursor_index - visible_lines + 1
        
        # 绘制文件列表
        for i in range(visible_lines):
            entry_idx = self.scroll_offset + i
            if entry_idx >= len(entries):
                break
            
            entry = entries[entry_idx]
            y_pos = i
            
            # 选择标记
            mark = "✓" if entry_idx in self.marked_entries else " "
            
            # 光标
            cursor = "→" if entry_idx == self.cursor_index else " "
            
            # 图标和颜色
            if entry['is_dir']:
                icon = "📁"
                color = curses.color_pair(3) if curses.has_colors() else 0
            else:
                icon = "📄"
                color = curses.color_pair(4) if curses.has_colors() else 0
            
            # 选中项高亮
            if entry_idx == self.cursor_index:
                color |= curses.A_REVERSE
            
            # 文件名（截断以适应宽度）
            name = entry['name']
            max_name_len = max(10, width - 30)
            if len(name) > max_name_len:
                name = name[:max_name_len-3] + "..."
            
            # 大小
            size_str = self.format_size(entry['size']) if not entry['is_dir'] else "<DIR>"
            
            # 绘制行
            line = f"{cursor} [{mark}] {icon} {name:<{max_name_len}} {size_str:>10}"
            self.safe_addstr(self.main_win, y_pos, 1, line[:width-2], color)
        
        self.main_win.refresh()
    
    def show_error(self, message):
        """显示错误消息"""
        self.draw_status(f"错误: {message}")
        self.main_win.getch()
    
    def show_message(self, message):
        """显示消息"""
        self.draw_status(message)
        self.main_win.getch()
    
    def navigate_to_path(self, path):
        """导航到指定路径"""
        if not path or path == "/":
            self.current_cluster = 0
            self.current_path = "/"
            return True
            
        parts = [p for p in path.strip('/').split('/') if p]
        cluster = 0
        current_path = "/"
        
        for part in parts:
            entries = self.image.get_dir_entries(cluster)
            found = False
            for _, entry in entries:
                if len(entry) >= 11 and entry[11] & 0x10:
                    try:
                        short_name = entry[:11].decode('ascii', errors='replace').strip()
                        if short_name.rstrip().upper() == part.upper():
                            cluster = struct.unpack('<H', entry[26:28])[0] if self.image.fs_type == 'FAT12' else struct.unpack('<I', entry[26:28] + b'\x00\x00')[0]
                            current_path = os.path.join(current_path, part).replace('\\', '/')
                            found = True
                            break
                    except:
                        continue
            
            if not found:
                self.show_error(f"目录 '{part}' 不存在")
                return False
        
        self.current_cluster = cluster
        self.current_path = current_path
        self.cursor_index = 0
        self.scroll_offset = 0
        self.marked_entries.clear()
        return True
    
    def input_dialog(self, title, prompt, default=""):
        """通用输入对话框"""
        height, width = self.screen.getmaxyx()
        
        # 计算对话框尺寸
        dialog_height = 8
        dialog_width = min(60, width - 10)
        dialog_y = (height - dialog_height) // 2
        dialog_x = (width - dialog_width) // 2
        
        dialog_win = curses.newwin(dialog_height, dialog_width, dialog_y, dialog_x)
        try:
            dialog_win.bkgd(' ', curses.color_pair(7))
        except:
            dialog_win.bkgd(' ')
        dialog_win.box()
        dialog_win.keypad(True)
        
        # 标题
        self.safe_addstr(dialog_win, 1, 2, title, curses.A_BOLD)
        
        # 提示
        self.safe_addstr(dialog_win, 3, 2, prompt)
        
        # 输入框
        input_y = 5
        input_x = 2
        input_width = dialog_width - 4
        
        # 绘制输入框边框
        dialog_win.addch(input_y, input_x - 1, '[')
        dialog_win.addch(input_y, input_x + input_width, ']')
        
        # 启用Tab补全
        enable_tab_completion()
        
        # 获取输入
        curses.echo()
        dialog_win.move(input_y, input_x)
        dialog_win.refresh()
        
        # 读取输入
        input_str = default
        dialog_win.addstr(input_y, input_x, input_str)
        
        while True:
            key = dialog_win.getch()
            
            if key == 10 or key == 13:  # Enter
                break
            elif key == 27:  # ESC
                input_str = ""
                break
            elif key == curses.KEY_BACKSPACE or key == 127:  # Backspace
                if len(input_str) > 0:
                    input_str = input_str[:-1]
                    dialog_win.addstr(input_y, input_x, ' ' * len(input_str) + ' ')
                    dialog_win.move(input_y, input_x)
                    dialog_win.addstr(input_y, input_x, input_str)
            elif 32 <= key <= 126:  # 可打印字符
                input_str += chr(key)
                dialog_win.addstr(input_y, input_x, input_str)
            
            dialog_win.refresh()
        
        curses.noecho()
        disable_tab_completion()
        
        del dialog_win
        self.screen.touchwin()
        self.screen.refresh()
        
        return input_str.strip()
    
    def confirm_dialog(self, title, message):
        """确认对话框"""
        height, width = self.screen.getmaxyx()
        
        # 计算对话框尺寸
        dialog_height = 8
        dialog_width = min(60, width - 10)
        dialog_y = (height - dialog_height) // 2
        dialog_x = (width - dialog_width) // 2
        
        dialog_win = curses.newwin(dialog_height, dialog_width, dialog_y, dialog_x)
        try:
            dialog_win.bkgd(' ', curses.color_pair(7))
        except:
            dialog_win.bkgd(' ')
        dialog_win.box()
        dialog_win.keypad(True)
        
        # 标题
        self.safe_addstr(dialog_win, 1, 2, title, curses.A_BOLD)
        
        # 消息
        self.safe_addstr(dialog_win, 3, 2, message)
        
        # 选项
        self.safe_addstr(dialog_win, 5, 2, "y: 确认 | n: 取消 | ESC: 取消")
        
        dialog_win.refresh()
        
        while True:
            key = dialog_win.getch()
            if key == ord('y') or key == ord('Y'):
                result = True
                break
            elif key == ord('n') or key == ord('N') or key == 27:  # ESC
                result = False
                break
        
        del dialog_win
        self.screen.touchwin()
        self.screen.refresh()
        
        return result
    
    def open_image_dialog(self):
        """打开镜像对话框"""
        path = self.input_dialog("打开镜像", "镜像文件路径:", "")
        if not path:
            return
        
        path = os.path.abspath(path)
        
        if not os.path.exists(path):
            self.show_error(f"文件 '{path}' 不存在")
            return
        
        format_name = self.input_dialog("指定格式", "格式 (留空自动检测):", "")
        if not format_name:
            format_name = None
        
        try:
            self.image = FatImage(path, format_name)
            self.current_path = "/"
            self.current_cluster = 0
            self.marked_entries.clear()
            self.cursor_index = 0
            self.scroll_offset = 0
            self.draw_status(f"✅ 成功打开镜像: {path}")
        except Exception as e:
            self.show_error(f"❌ 错误: {e}")
    
    def add_file_dialog(self):
        """添加文件对话框"""
        if not self.image:
            self.show_error("请先打开镜像文件")
            return
        
        source = self.input_dialog("添加文件", "源文件路径:", "")
        if not source:
            return
        
        source = os.path.abspath(source)
        
        if not os.path.exists(source):
            self.show_error(f"源文件 '{source}' 不存在")
            return
        
        default_name = os.path.basename(source)
        target = self.input_dialog("目标文件名", f"目标文件名 (默认: {default_name}):", default_name)
        if not target:
            target = default_name
        
        create_parents = self.confirm_dialog("创建父目录", f"创建父目录 '{os.path.dirname(target)}'?")
        
        try:
            if create_parents:
                parent_path = os.path.dirname(target)
                if parent_path:
                    if not self.navigate_to_path(parent_path):
                        self.show_error(f"无法创建父目录: {parent_path}")
                        return
                    target = os.path.basename(target)
            
            if self.image.find_entry(self.current_cluster, target)[0]:
                overwrite = self.confirm_dialog("覆盖文件", f"文件 '{target}' 已存在，覆盖?")
                if not overwrite:
                    self.draw_status("操作取消")
                    return
                else:
                    self.image.delete_entry(self.current_cluster, target)
            
            file_size = os.path.getsize(source)
            clusters = self.image.alloc_cluster_chain(file_size)
            self.image.write_file_data(clusters, source)
            self.image.create_dir_entry(self.current_cluster, target, 0x20, clusters[0], file_size)
            self.image.write_back()
            self.draw_status(f"✅ 成功添加: {target}")
        except Exception as e:
            self.show_error(f"❌ 错误: {e}")
    
    def create_directory_dialog(self):
        """创建目录对话框"""
        if not self.image:
            self.show_error("请先打开镜像文件")
            return
        
        dir_name = self.input_dialog("创建目录", "目录名:", "")
        if not dir_name:
            return
        
        create_parents = self.confirm_dialog("创建父目录", f"创建父目录 '{os.path.dirname(dir_name)}'?")
        
        try:
            if create_parents:
                parent_path = os.path.dirname(dir_name)
                if parent_path:
                    if not self.navigate_to_path(parent_path):
                        self.show_error(f"无法创建父目录: {parent_path}")
                        return
                    dir_name = os.path.basename(dir_name)
            
            self.image.create_directory(self.current_cluster, dir_name)
            self.image.write_back()
            self.draw_status(f"✅ 成功创建目录: {dir_name}")
        except Exception as e:
            self.show_error(f"❌ 错误: {e}")
    
    def delete_entry_dialog(self):
        """删除文件/目录对话框"""
        if not self.image:
            self.show_error("请先打开镜像文件")
            return
        
        try:
            entries = self.image.list_directory(self.current_cluster)
        except Exception as e:
            self.show_error(f"❌ 读取目录失败: {e}")
            return
        
        if not entries:
            self.show_error("当前目录为空")
            return
        
        # 显示选择列表
        selected = self.select_item_dialog("删除文件/目录", "选择要删除的项目:", entries)
        if selected is None:
            return
        
        entry = entries[selected]
        recursive = False
        if entry['is_dir']:
            recursive = self.confirm_dialog("递归删除", f"递归删除目录 '{entry['name']}' 及其内容?")
        
        confirm = self.confirm_dialog("确认删除", f"确定要删除 '{entry['name']}'?")
        if not confirm:
            return
        
        try:
            self.image.delete_entry(self.current_cluster, entry['name'], recursive)
            self.image.write_back()
            self.draw_status(f"✅ 已删除: {entry['name']}")
        except Exception as e:
            self.show_error(f"❌ 删除失败: {e}")
    
    def select_item_dialog(self, title, prompt, items):
        """选择项目对话框"""
        height, width = self.screen.getmaxyx()
        
        # 计算对话框尺寸
        dialog_height = min(len(items) + 6, height - 4)
        dialog_width = min(60, width - 4)
        dialog_y = (height - dialog_height) // 2
        dialog_x = (width - dialog_width) // 2
        
        dialog_win = curses.newwin(dialog_height, dialog_width, dialog_y, dialog_x)
        try:
            dialog_win.bkgd(' ', curses.color_pair(7))
        except:
            dialog_win.bkgd(' ')
        dialog_win.box()
        dialog_win.keypad(True)
        
        # 标题
        self.safe_addstr(dialog_win, 1, 2, title, curses.A_BOLD)
        self.safe_addstr(dialog_win, 2, 2, prompt)
        
        # 显示项目列表
        for i, item in enumerate(items[:dialog_height-6]):
            icon = "📁" if item['is_dir'] else "📄"
            size_str = self.format_size(item['size']) if not item['is_dir'] else "<DIR>"
            text = f"{i+1}. {icon} {item['name']} ({size_str})"
            self.safe_addstr(dialog_win, 4 + i, 2, text)
        
        # 提示
        self.safe_addstr(dialog_win, dialog_height-2, 2, "选择编号 (0取消):")
        
        dialog_win.refresh()
        
        # 获取选择
        curses.echo()
        dialog_win.move(dialog_height-2, 20)
        
        choice = ""
        while True:
            key = dialog_win.getch()
            if key == 10 or key == 13:  # Enter
                break
            elif key == 27:  # ESC
                choice = "0"
                break
            elif key == curses.KEY_BACKSPACE or key == 127:  # Backspace
                if len(choice) > 0:
                    choice = choice[:-1]
                    dialog_win.addstr(dialog_height-2, 20, ' ' * len(choice) + ' ')
                    dialog_win.move(dialog_height-2, 20)
                    dialog_win.addstr(dialog_height-2, 20, choice)
            elif 48 <= key <= 57:  # 数字
                choice += chr(key)
                dialog_win.addstr(dialog_height-2, 20, choice)
            
            dialog_win.refresh()
        
        curses.noecho()
        
        del dialog_win
        self.screen.touchwin()
        self.screen.refresh()
        
        if not choice.isdigit() or int(choice) == 0:
            return None
        
        idx = int(choice) - 1
        if idx < 0 or idx >= len(items):
            return None
        
        return idx
    
    def extract_file_dialog(self):
        """提取文件对话框"""
        if not self.image:
            self.show_error("请先打开镜像文件")
            return
        
        try:
            entries = self.image.list_directory(self.current_cluster)
        except Exception as e:
            self.show_error(f"❌ 读取目录失败: {e}")
            return
        
        # 过滤出文件（非目录）
        files = [e for e in entries if not e['is_dir']]
        
        if not files:
            self.show_error("当前目录没有文件可提取")
            return
        
        # 选择要提取的文件
        selected = self.select_item_dialog("提取文件", "选择要提取的文件:", files)
        if selected is None:
            return
        
        file_entry = files[selected]
        
        # 获取保存路径
        default_path = os.path.abspath(file_entry['name'])
        save_path = self.input_dialog("提取文件", f"保存到 (默认: {default_path}):", default_path)
        if not save_path:
            save_path = default_path
        else:
            save_path = os.path.abspath(save_path)
        
        # 检查文件是否已存在
        if os.path.exists(save_path):
            overwrite = self.confirm_dialog("覆盖文件", f"文件 '{save_path}' 已存在，覆盖?")
            if not overwrite:
                self.draw_status("操作取消")
                return
        
        try:
            # 读取文件数据
            self.draw_status("正在读取文件数据...")
            data = self.image.read_file_data(file_entry['start_cluster'], file_entry['size'])
            
            # 写入本地文件
            self.draw_status("正在写入本地文件...")
            with open(save_path, 'wb') as f:
                f.write(data)
            
            self.draw_status(f"✅ 成功提取: {save_path} ({self.format_size(len(data))})")
        except Exception as e:
            self.show_error(f"❌ 提取失败: {e}")
    
    def batch_operations_menu(self):
        """批量操作菜单"""
        if not self.image or not self.marked_entries:
            self.show_error("没有标记任何项目")
            return
        
        height, width = self.screen.getmaxyx()
        
        # 确保菜单尺寸不超过屏幕
        menu_height = 10
        menu_width = 40
        menu_y = (height - menu_height) // 2
        menu_x = (width - menu_width) // 2
        
        menu_win = curses.newwin(menu_height, menu_width, menu_y, menu_x)
        try:
            menu_win.bkgd(' ', curses.color_pair(7))
        except:
            menu_win.bkgd(' ')
        menu_win.box()
        menu_win.keypad(True)
        
        # 标题
        title = "批量操作"
        self.safe_addstr(menu_win, 1, 2, title, curses.A_BOLD)
        
        # 菜单项
        entries = self.image.list_directory(self.current_cluster)
        marked_items = [entries[i] for i in self.marked_entries]
        
        menu_items = [
            "1. 批量删除",
            "2. 批量提取",
            "3. 清除标记",
            "0. 返回"
        ]
        
        for i, item in enumerate(menu_items):
            self.safe_addstr(menu_win, 3 + i, 2, item)
        
        menu_win.refresh()
        
        # 等待选择
        while True:
            key = menu_win.getch()
            if key == ord('1'):
                self.batch_delete(marked_items)
                break
            elif key == ord('2'):
                self.batch_extract(marked_items)
                break
            elif key == ord('3'):
                self.marked_entries.clear()
                self.draw_status("已清除所有标记")
                break
            elif key == ord('0') or key == 27:  # ESC
                break
        
        del menu_win
        self.screen.touchwin()
        self.screen.refresh()
    
    def batch_delete(self, marked_items):
        """批量删除"""
        confirm = self.confirm_dialog("批量删除", f"确认删除 {len(marked_items)} 个项目?")
        if not confirm:
            return
        
        recursive = self.confirm_dialog("递归删除", "递归删除目录内容?")
        
        deleted = 0
        failed = 0
        
        for item in marked_items:
            try:
                self.image.delete_entry(self.current_cluster, item['name'], recursive)
                deleted += 1
                self.draw_status(f"✅ 已删除: {item['name']}")
            except Exception as e:
                failed += 1
                self.draw_status(f"❌ 删除失败 {item['name']}: {e}")
        
        self.image.write_back()
        self.marked_entries.clear()
        self.draw_status(f"批量删除完成: 成功 {deleted}, 失败 {failed}")
    
    def batch_extract(self, marked_items):
        """批量提取"""
        files = [item for item in marked_items if not item['is_dir']]
        
        if not files:
            self.show_error("没有标记任何文件")
            return
        
        # 获取输出目录
        default_dir = os.path.abspath('./extracted_files')
        output_dir = self.input_dialog("批量提取", f"输出目录 (默认: {default_dir}):", default_dir)
        if not output_dir:
            output_dir = default_dir
        
        output_dir = os.path.abspath(output_dir)
        
        try:
            os.makedirs(output_dir, exist_ok=True)
        except Exception as e:
            self.show_error(f"❌ 无法创建输出目录: {e}")
            return
        
        extracted = 0
        failed = 0
        total_size = 0
        
        for file_entry in files:
            try:
                data = self.image.read_file_data(file_entry['start_cluster'], file_entry['size'])
                save_path = os.path.join(output_dir, file_entry['name'])
                with open(save_path, 'wb') as f:
                    f.write(data)
                
                extracted += 1
                total_size += len(data)
                self.draw_status(f"✅ 已提取: {file_entry['name']} ({self.format_size(len(data))})")
            except Exception as e:
                failed += 1
                self.draw_status(f"❌ 提取失败 {file_entry['name']}: {e}")
        
        self.draw_status(f"批量提取完成: 成功 {extracted}, 失败 {failed} | 总大小: {self.format_size(total_size)} | 输出目录: {output_dir}")
    
    def refresh_display(self):
        """刷新显示"""
        if self.image:
            try:
                self.image.write_back()
                self.draw_status("✅ 镜像已刷新")
            except Exception as e:
                self.show_error(f"❌ 刷新失败: {e}")
    
    def toggle_mark(self):
        """切换当前项目的标记状态"""
        if self.cursor_index in self.marked_entries:
            self.marked_entries.remove(self.cursor_index)
        else:
            self.marked_entries.add(self.cursor_index)
    
    def update_vim_selection(self):
        """更新Vim模式下的选择范围"""
        if not self.vim_mode:
            return
        
        self.marked_entries.clear()
        start = min(self.vim_start_index, self.cursor_index)
        end = max(self.vim_start_index, self.cursor_index)
        
        for i in range(start, end + 1):
            self.marked_entries.add(i)
    
    def run(self):
        """运行ncurses界面"""
        try:
            self.init_curses()
            
            while True:
                self.draw_header()
                self.draw_file_list()
                self.draw_status()
                
                key = self.main_win.getch()
                
                if key == ord('q') or key == ord('Q'):
                    break
                
                elif key == ord('o') or key == ord('O'):
                    self.open_image_dialog()
                
                elif key == ord('a') or key == ord('A'):
                    if self.image:
                        entries = self.image.list_directory(self.current_cluster)
                        self.marked_entries = set(range(len(entries)))
                        self.draw_status("已全选所有项目")
                
                elif key == ord('n') or key == ord('N'):
                    self.marked_entries.clear()
                    self.draw_status("已清除所有标记")
                
                elif key == ord('v') or key == ord('V'):
                    self.vim_mode = not self.vim_mode
                    if self.vim_mode:
                        self.vim_start_index = self.cursor_index
                        self.draw_status("已进入Vim模式")
                    else:
                        self.draw_status("已退出Vim模式")
                
                elif key == ord(' '):  # 空格键
                    if self.image:
                        self.toggle_mark()
                        self.update_vim_selection()
                
                elif key == curses.KEY_UP:
                    if self.image and self.cursor_index > 0:
                        self.cursor_index -= 1
                        if self.vim_mode:
                            self.update_vim_selection()
                
                elif key == curses.KEY_DOWN:
                    if self.image:
                        entries = self.image.list_directory(self.current_cluster)
                        if self.cursor_index < len(entries) - 1:
                            self.cursor_index += 1
                            if self.vim_mode:
                                self.update_vim_selection()
                
                elif key == curses.KEY_ENTER or key == 10 or key == 13:
                    if self.image:
                        entries = self.image.list_directory(self.current_cluster)
                        if 0 <= self.cursor_index < len(entries):
                            entry = entries[self.cursor_index]
                            if entry['is_dir']:
                                new_path = os.path.join(self.current_path, entry['name']).replace('\\', '/')
                                self.navigate_to_path(new_path)
                            else:
                                self.toggle_mark()
                
                elif key == ord('b') or key == ord('B'):
                    if self.current_path != "/":
                        parent_path = os.path.dirname(self.current_path.rstrip('/'))
                        if not parent_path:
                            parent_path = "/"
                        self.navigate_to_path(parent_path)
                
                elif key == ord('+'):  # 添加文件
                    self.add_file_dialog()
                
                elif key == ord('-'):  # 创建目录
                    self.create_directory_dialog()
                
                elif key == ord('d'):  # 删除文件/目录
                    self.delete_entry_dialog()
                
                elif key == ord('e'):  # 提取文件
                    self.extract_file_dialog()
                
                elif key == ord('r'):  # 刷新显示
                    self.refresh_display()
                
                elif key == ord('*'):  # 批量操作
                    self.batch_operations_menu()
                
                elif key == curses.KEY_F1:
                    self.show_help()
        
        except KeyboardInterrupt:
            pass
        except Exception as e:
            self.cleanup_curses()
            print(f"程序崩溃: {e}")
            import traceback
            traceback.print_exc()
        finally:
            self.cleanup_curses()
    
    def show_help(self):
        """显示帮助"""
        height, width = self.screen.getmaxyx()
        
        # 确保帮助窗口尺寸合理
        help_height = min(20, height - 4)
        help_width = min(60, width - 4)
        help_y = max(0, (height - help_height) // 2)
        help_x = max(0, (width - help_width) // 2)
        
        help_win = curses.newwin(help_height, help_width, help_y, help_x)
        try:
            help_win.bkgd(' ', curses.color_pair(7))
        except:
            help_win.bkgd(' ')
        help_win.box()
        help_win.keypad(True)
        
        help_text = [
            "FAT12/FAT32 镜像管理工具 - 帮助",
            "",
            "基本操作:",
            "  ↑/↓        : 上下移动光标",
            "  Enter      : 进入目录/切换标记",
            "  Space      : 切换项目标记",
            "  a          : 全选所有项目",
            "  n          : 清除所有标记",
            "  v          : 切换Vim模式",
            "",
            "Vim模式:",
            "  j/k        : 上下移动光标",
            "  Space      : 切换标记并更新选择范围",
            "",
            "文件操作:",
            "  o          : 打开镜像文件",
            "  +          : 添加文件到镜像",
            "  -          : 创建目录",
            "  d          : 删除文件/目录",
            "  e          : 提取文件",
            "  r          : 刷新显示",
            "  *          : 批量操作菜单",
            "  b          : 返回上级目录",
            "  q          : 退出程序",
            "",
            "按任意键继续..."
        ]
        
        for i, line in enumerate(help_text):
            if i < help_height - 1:
                self.safe_addstr(help_win, i + 1, 2, line)
        
        help_win.refresh()
        help_win.getch()
        del help_win
        self.screen.touchwin()
        self.screen.refresh()

# ==================== 主程序 ====================
def main():
    ui = NcursesUI()
    ui.run()

if __name__ == '__main__':
    main()
