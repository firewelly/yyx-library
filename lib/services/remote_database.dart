import 'dart:convert';

import 'package:http/http.dart' as http;
import 'package:sqflite/sqflite.dart' show DatabaseExecutor;

import '../models/models.dart';
import '../utils/zh_converter.dart';
import 'database_service.dart';
import '../l10n/s.dart';

/// 远程书库模式（路线 B）：所有数据经同源 /api 访问 NAS 上的共享数据库。
///
/// 继承 [DatabaseService] 以保持 Provider 类型兼容，
/// 仅覆写远程支持的方法；未覆写的方法在远程模式下不可用（抛出 [UnsupportedError]）。
class RemoteDatabaseService extends DatabaseService {
  final String baseUrl; // 例如 ''（同源）或 'http://nas:8765'
  final http.Client _http = http.Client();

  RemoteDatabaseService({this.baseUrl = ''}) : super();

  Uri _u(String path, [Map<String, String>? q]) {
    final query = q == null || q.isEmpty ? '' : '?${Uri(queryParameters: q).query}';
    return Uri.parse('$baseUrl/api$path$query');
  }

  Future<Object?> _getJson(String path, [Map<String, String>? q, Duration? timeout]) async {
    final res = await _http.get(_u(path, q)).timeout(timeout ?? const Duration(seconds: 30));
    if (res.statusCode != 200) {
      throw Exception(t('API {path} 失败: HTTP {p2}', {'path': path, 'p2': res.statusCode}));
    }
    return jsonDecode(utf8.decode(res.bodyBytes)) as Object?;
  }

  Future<Object?> _sendJson(String method, String path, Map<String, Object?> body) async {
    final req = http.Request(method, _u(path))
      ..headers['content-type'] = 'application/json'
      ..body = jsonEncode(body);
    // 写入可能携带整本书的章节（Web 导入上限 30MB），超时比查询放宽
    final res = await _http.send(req).timeout(const Duration(seconds: 120));
    final text = await res.stream.bytesToString();
    if (res.statusCode != 200) {
      throw Exception(t('API {method} {path} 失败: HTTP {p3}', {'method': method, 'path': path, 'p3': res.statusCode}));
    }
    return text.isEmpty ? null : jsonDecode(text) as Object?;
  }

  @override
  Future<void> initialize() async {
    // 远程模式不打开本地数据库；健康检查在 main.dart 中完成
  }

  Book _bookFrom(Object? row) {
    final m = Map<String, Object?>.from(row as Map);
    final book = Book.fromJson(m);
    // chapterCount/tags 不在 fromJson 序列化范围，手动补
    return book.copyWith(
      chapterCount: (m['chapterCount'] as num?)?.toInt() ?? book.chapterCount,
    );
  }

  @override
  Future<List<Book>> listBooks({
    int page = 1,
    int perPage = 20,
    String sortBy = 'createdAt',
    String order = 'desc',
    int? tagId,
    String? status,
    int? minRating,
    String? searchQuery,
  }) async {
    final data = await _getJson('/books', {
      'page': '$page',
      'perPage': '$perPage',
      'sortBy': sortBy,
      'order': order,
      if (tagId != null) 'tagId': '$tagId',
      if (status != null && status.isNotEmpty) 'status': status,
      if (minRating != null && minRating > 0) 'minRating': '$minRating',
      if (searchQuery != null && searchQuery.isNotEmpty) 'search': searchQuery,
    }) as Map;
    return [
      for (final row in (data['books'] as List)) _bookFrom(row),
    ];
  }

  @override
  Future<List<Book>> searchBooks(String query, {bool searchContent = false, String field = 'title'}) async {
    if (query.trim().isEmpty) return [];
    var variants = <String>[query.trim()];
    try {
      await ZhConverter.instance.ensureLoaded();
      variants = ZhConverter.instance.searchVariants(query);
    } catch (_) {}
    // fields：服务端按字段过滤（书名精确/前缀/包含的相关性排序在服务端完成）
    final fields = switch (field) {
      'author' => 'author',
      'all' => 'title,author,summary,chapter',
      _ => 'title',
    };
    final data = await _getJson('/books', {
      'perPage': '200',
      'search': query.trim(),
      'variants': variants.join(','),
      'fields': fields,
      // 搜索模式不用 total；大库下跳过 COUNT 全表扫描（约 10s）
      'count': '0',
      // 全部字段模式在大库（章节标题索引千万行、HDD 冷缓存）下扫描可达分钟级，
      // 搜索专用放宽到 120s，避免 30s 默认超时直接报「加载失败」
    }, const Duration(seconds: 120)) as Map;
    return [for (final row in (data['books'] as List)) _bookFrom(row)];
  }

  @override
  Future<Book?> getBook(int id) async {
    try {
      final row = await _getJson('/books/$id');
      return row == null ? null : _bookFrom(row);
    } catch (_) {
      return null;
    }
  }

  @override
  Future<int> getBookCount({String? status, int? tagId}) async {
    final data = await _getJson('/books', {
      'perPage': '1',
      if (status != null && status.isNotEmpty) 'status': status,
      if (tagId != null) 'tagId': '$tagId',
    }) as Map;
    return data['total'] as int;
  }

  @override
  Future<List<Chapter>> getChapterList(int bookId) async {
    final data = await _getJson('/books/$bookId/chapters') as Map;
    return [
      for (final row in (data['chapters'] as List))
        Chapter.fromJson({...row as Map<String, Object?>, 'content': ''}),
    ];
  }

  @override
  Future<String?> getChapterContent(int chapterId) async {
    final row = await _getJson('/chapters/$chapterId') as Map?;
    return row == null ? null : row['content'] as String?;
  }

  @override
  Future<List<Tag>> getAllTags() async {
    final data = await _getJson('/tags') as Map;
    return [for (final row in (data['tags'] as List)) Tag.fromJson(row as Map<String, Object?>)];
  }

  @override
  Future<int> getBookCountByTag(int tagId) async {
    final data = await _getJson('/tags') as Map;
    for (final row in (data['tags'] as List)) {
      final m = row as Map;
      if (m['id'] == tagId) return (m['bookCount'] as num).toInt();
    }
    return 0;
  }

  @override
  Future<LibraryStats> getStats() async {
    // 大库冷启动首次统计可能整分钟（服务端会缓存，之后即时）
    final d = await _getJson('/stats', null, const Duration(seconds: 120)) as Map;
    List<Book> booksOf(List rows) => [
          for (final row in rows) _bookFrom(row),
        ];
    return LibraryStats(
      totalBooks: (d['totalBooks'] as num).toInt(),
      totalChapters: (d['totalChapters'] as num).toInt(),
      totalWords: (d['totalWords'] as num).toInt(),
      totalAuthors: (d['totalAuthors'] as num).toInt(),
      totalTags: (d['totalTags'] as num).toInt(),
      statusDistribution: (d['statusDistribution'] as Map)
          .map((k, v) => MapEntry(k as String, (v as num).toInt())),
      ratingDistribution: (d['ratingDistribution'] as Map)
          .map((k, v) => MapEntry(int.parse(k as String), (v as num).toInt())),
      topTags: [
        for (final r in (d['topTags'] as List))
          TagCount(
            name: (r as Map)['name'] as String,
            color: (r['color'] as String?) ?? '#1976D2',
            count: (r['c'] as num).toInt(),
          ),
      ],
      topAuthors: [
        for (final r in (d['topAuthors'] as List))
          AuthorCount(name: (r as Map)['name'] as String, count: (r['c'] as num).toInt()),
      ],
      recentlyRead: booksOf(d['recentlyRead'] as List),
    );
  }

  // ==================== 用户数据（进度/书签/笔记） ====================

  @override
  Future<ReadingProgress?> getProgress(int bookId) async {
    final row = await _getJson('/user/progress', {'bookId': '$bookId'});
    if (row == null) return null;
    return ReadingProgress.fromJson((row as Map).cast<String, Object?>());
  }

  @override
  Future<ReadingProgress> updateProgress(int bookId, int chapterId, {int scrollPosition = 0}) async {
    final row = await _sendJson('POST', '/user/progress', {
      'bookId': bookId,
      'chapterId': chapterId,
      'scrollPosition': scrollPosition,
    }) as Map;
    return ReadingProgress.fromJson(row.cast<String, Object?>());
  }

  @override
  Future<List<Bookmark>> getBookmarks(int bookId) async {
    final data = await _getJson('/user/bookmarks', {'bookId': '$bookId'}) as Map;
    return [
      for (final row in (data['bookmarks'] as List))
        Bookmark.fromJson((row as Map).cast<String, Object?>()),
    ];
  }

  @override
  Future<Bookmark> createBookmark(Bookmark bookmark) async {
    final row = await _sendJson('POST', '/user/bookmarks', {
      'bookId': bookmark.bookId,
      'chapterId': bookmark.chapterId,
      'position': bookmark.position,
      'title': bookmark.title,
      'note': bookmark.note,
    }) as Map;
    return Bookmark.fromJson(row.cast<String, Object?>());
  }

  @override
  Future<bool> deleteBookmark(int id) async {
    await _sendJson('DELETE', '/user/bookmarks/$id', {});
    return true;
  }

  @override
  Future<List<Note>> getNotesByBook(int bookId) async {
    final data = await _getJson('/user/notes', {'bookId': '$bookId'}) as Map;
    return [
      for (final row in (data['notes'] as List))
        Note.fromJson((row as Map).cast<String, Object?>()),
    ];
  }

  @override
  Future<Note> createNote(Note note) async {
    final row = await _sendJson('POST', '/user/notes', {
      'bookId': note.bookId,
      'chapterId': note.chapterId,
      'position': note.position,
      'content': note.content,
    }) as Map;
    return Note.fromJson(row.cast<String, Object?>());
  }

  @override
  Future<Note> updateNote(Note note) async {
    final row = await _sendJson('PUT', '/user/notes/${note.id}', {
      'content': note.content,
    }) as Map;
    return Note.fromJson(row.cast<String, Object?>());
  }

  @override
  Future<bool> deleteNote(int id) async {
    await _sendJson('DELETE', '/user/notes/$id', {});
    return true;
  }

  // ==================== 远程导入写入 ====================
  // 书库类写入经同源 /api 落到 NAS 书库（服务端 2026-10 起提供导入写入端点）。
  // executor 参数在远程模式下无意义（无跨请求事务），一律忽略。

  Map<String, Object?> _bookBody(Book b) {
    final map = Map<String, Object?>.from(b.toJson());
    map.remove('id');
    map.remove('tags');
    map['tags'] = [for (final t in b.tags) t.name];
    return map;
  }

  Map<String, Object?> _chapterBody(Chapter c) => {
        'chapterNumber': c.chapterNumber,
        'originalOrder': c.originalOrder,
        'title': c.title,
        'content': c.content,
        'sourceUrl': c.sourceUrl,
        'sourceFormat': c.sourceFormat,
        'createdAt': c.createdAt,
        'updatedAt': c.updatedAt,
      };

  @override
  Future<Book?> findBookByTitleAndAuthor(String title, {String? author}) async {
    final row = await _getJson('/books/by-title', {
      'title': title,
      if (author != null && author.isNotEmpty) 'author': author,
    });
    return row == null ? null : _bookFrom(row);
  }

  @override
  Future<Book> createBook(Book book, {DatabaseExecutor? executor}) async {
    final row = await _sendJson('POST', '/books', _bookBody(book)) as Map;
    return _bookFrom(row);
  }

  @override
  Future<Book> updateBook(Book book) async {
    if (book.id == null) throw ArgumentError('Book ID cannot be null for update');
    final row = await _sendJson('PUT', '/books/${book.id}', _bookBody(book)) as Map;
    return _bookFrom(row);
  }

  @override
  Future<void> touchBook(int bookId) async {
    await _sendJson('POST', '/books/$bookId/touch', {});
  }

  @override
  Future<Chapter> createChapter(Chapter chapter, {DatabaseExecutor? executor}) async {
    final row = await _sendJson(
      'POST',
      '/books/${chapter.bookId}/chapters',
      _chapterBody(chapter),
    ) as Map;
    return _chapterWithIds(chapter, row);
  }

  @override
  Future<List<Chapter>> createChaptersBatch(
    List<Chapter> chapters, {
    DatabaseExecutor? executor,
  }) async {
    if (chapters.isEmpty) return const [];
    final data = await _sendJson(
      'POST',
      '/books/${chapters.first.bookId}/chapters',
      {'chapters': [for (final c in chapters) _chapterBody(c)]},
    ) as Map;
    final rows = (data['chapters'] as List).cast<Map>();
    return [
      for (var i = 0; i < chapters.length; i++) _chapterWithIds(chapters[i], rows[i]),
    ];
  }

  Chapter _chapterWithIds(Chapter c, Map row) => c.copyWith(
        id: (row['id'] as num?)?.toInt(),
        createdAt: (row['createdAt'] as String?) ?? c.createdAt,
        updatedAt: (row['updatedAt'] as String?) ?? c.updatedAt,
      );

  @override
  Future<int> updateChapterContent(int chapterId, String newContent) async {
    final row = await _sendJson('PUT', '/chapters/$chapterId/content', {
      'content': newContent,
    }) as Map;
    return (row['oldLength'] as num?)?.toInt() ?? 0;
  }

  @override
  Future<T> runInTransaction<T>(Future<T> Function(DatabaseExecutor? txn) fn) {
    // 远程无跨请求事务：每个写端点各自原子。整书导入中途失败会留下
    // 缺章的半本书，但重新导入走增量合并路径即可补齐（自愈）。
    return fn(null);
  }

  @override
  Future<bool> deleteBook(int id) async {
    final row = await _sendJson('DELETE', '/books/$id', {}) as Map;
    return row['deleted'] == true;
  }
}
